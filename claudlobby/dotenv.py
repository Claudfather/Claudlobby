"""The .env file reader and writer used across the compositor.

Hand-rolled because the .env files claudlobby reads are simple shell-style
files, not the full POSIX env-var grammar. Helpers:

  - read(path)               → parse to dict, strips `export ` prefix and quotes
  - written(path)            → each name's last line as the file holds it
  - set_key, set_keys, remove_key
                             → change a key's lines, or several keys' in one
                               step, and no other byte
  - lines_for(path, name)    → the lines that remove_key takes out
  - edit(path, change)       → what these and a render's empty lines go
                               through: one lock, one private atomic write
  - set_key_file(...)        → save a key that is a file, under state/keys/
  - _write_config(...)       → the one private writer: 0600 temp file, fsync,
                               read back, atomic replace (shared with fleet
                               setup); the file keeps an existing one's owner
                               read and write bits, so 0400 stays 0400
  - refuse_unsafe_destination(path) → refuse a symlink, a non-regular file or
                               another account's file before any private write

Lives in its own module so the commands, compositor, and validator can
share .env handling without circular imports.

The line that is written is `export NAME='VALUE'`, and
documentation/env-file-grammar.md is its definition.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
import errno
import fcntl
from itertools import count
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from pathlib import Path

from .command_result import CommandFailure

_log = logging.getLogger(__name__)


class NotText(UnicodeDecodeError):
    """A file that is not UTF-8 text, in words that name the file and the line and nothing in it."""

    def __str__(self) -> str:
        return self.reason


def read(path: Path) -> dict[str, str]:
    """Parse a .env file into {var: value}.

    Handles both `VAR=value` and `export VAR=value` forms. Parses
    shell-quoted values via shlex.split (handles shlex.quote output like
    ``'it'"'"'s'``). Returns {} if the file doesn't exist. Lines that
    start with `#` or have no `=` are skipped silently.
    """
    if not path.is_file():
        return {}
    try:
        return parse(path.read_text())
    except UnicodeDecodeError as exc:  # the same error, with the file and the line in it
        row = exc.object.count(b"\n", 0, exc.start) + 1
        raise NotText(exc.encoding, exc.object, exc.start, exc.end, f"{path} is not text (line {row})") from None


def parse(text: str) -> dict[str, str]:
    """:func:`read` for a text the caller already holds."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[len("export ") :].strip()
        v = v.strip()
        # Parse shell-quoted values (handles shlex.quote output like 'it'"'"'s')
        if v and v[0] in ('"', "'"):
            try:
                v = shlex.split(v)[0]
            except ValueError:
                # Malformed quoting — strip matching outer quotes as fallback
                if len(v) >= 2 and v[0] == v[-1]:
                    v = v[1:-1]
        if k:
            out[k] = v
    return out


def written(path: Path) -> dict[str, str]:
    """Each name's last line exactly as the file holds it, by the name
    :func:`read` gives the line. Lines are split at newlines alone and nothing
    is stripped, so a carriage return, a non-breaking space or a space after
    ``=``, which a shell keeps, is still there. Returns {} if the file
    doesn't exist."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_bytes().decode().split("\n"):
        name = line.split("=", 1)[0].strip()
        name = name[len("export ") :].strip() if name.startswith("export ") else name
        if "=" in line and name and not name.startswith("#"):
            out[name] = line
    return out


def _sync_parent(path: Path) -> None:
    parent_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def _kept_mode(destination: Path) -> int:
    """The mode the private writer gives ``destination``: an existing regular file's owner
    read and write bits (0640 and 0644 become 0600, 0400 stays 0400), else 0600."""
    try:
        info = os.lstat(destination)
    except FileNotFoundError:
        return 0o600
    return stat.S_IMODE(info.st_mode) & 0o600 if stat.S_ISREG(info.st_mode) else 0o600


def _write_config(destination: Path, content: bytes, *, replace: bool, prefix: str = ".fleet-yaml-",
                  last_check: Callable[[], None] | None = None) -> None:
    """Write ``content`` to ``destination`` from a temp file in its folder, 0600 from the first byte.

    The writer sets ``_kept_mode(destination)`` before syncing the temp file's content and
    metadata, then reads the temp file back. Any error up to and including the rename or
    link leaves the destination as it was and removes the temp file, and so does whatever
    ``last_check`` raises: a replacement calls it right before the rename. A folder fsync that
    fails after it logs a warning because the destination already names the new file.
    """
    fd, name = tempfile.mkstemp(prefix=prefix, dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w+b") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), _kept_mode(destination))
            os.fsync(stream.fileno())
            stream.seek(0)
            if stream.read() != content:
                raise OSError(errno.EIO, "the new file did not read back as it was written; the old one is unchanged",
                              str(destination))
        if replace:
            if last_check is not None:
                last_check()
            os.replace(temporary, destination)
        else:
            try:
                os.link(temporary, destination)
            except FileExistsError as exc:
                raise CommandFailure("conflict", "conflict: fleet configuration changed while setup was preparing") from exc
        try:
            _sync_parent(destination)
        except OSError as exc:
            _log.warning("%s: written, but its folder could not be synced: %s", destination.name, exc.strerror)
    finally:
        temporary.unlink(missing_ok=True)


def refuse_unsafe_destination(path: Path) -> None:
    """Refuse a private write over a link, a non-regular file or another account's file; nothing is touched.

    A rename would put a new file where the link was and leave the file it names, which others may use, as it is.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        real = os.path.realpath(path)
        kind = f"a symlink to {real}"
        hint = (f"make the change in {real} yourself, or replace the link with a regular file (copy the values in) "
                "and run the command again")
    elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        kind = "one file under more than one name (a hard link)"
        hint = "make it a file of its own (copy it, then rename the copy over it), then run the command again"
    elif not stat.S_ISREG(info.st_mode):
        kind, hint = "not a regular file", "move it away, then run the command again"
    elif info.st_uid != os.geteuid():
        kind = "owned by another account"
        hint = "make it owned by the account that runs this command, then run the command again"
    else:
        return
    raise CommandFailure("conflict", f"conflict: {path} is {kind}; left unchanged", hint=hint)


# ----------------------------------------------------------------------
# The one writer of .env files (documentation/env-file-grammar.md)
# ----------------------------------------------------------------------

_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
_VALUE = re.compile(r"[ -&(-~]*")  # printable ASCII without the single quote

# Names no key may take: a .env line for one can stop a bot's launch, or change what it launches.
# The first group belongs to the shell, the system loader and the interpreters a launch runs. The
# second names the programs and places the launch scripts read, and what start-bot.sh sets or clears
# for a session. The third is what bot.conf sets (composer.compose_bot_conf). A prefix covers a
# whole family, a script's own names (`_...`) among them. tests/test_env_writer.py reads the scripts
# and compose_bot_conf, and fails for a name of theirs that is missing here.
_RESERVED = frozenset("""
    ARGC CDPATH DYLD_INSERT_LIBRARIES DYLD_LIBRARY_PATH EGID ENV EUID FUNCNAME GID GROUPS HISTCMD HOME IFS
    LD_LIBRARY_PATH LD_PRELOAD LINENO NODE_OPTIONS OPTIND PATH PPID PYTHONHOME PYTHONPATH SECONDS SHELL
    SHELLOPTS TMPDIR TMUX TTYIDLE UID
    COLUMNS DIRSTACK ERRNO FUNCNEST HISTCHARS HISTSIZE KEYBOARD_HACK KEYTIMEOUT LINES LISTMAX MAILCHECK
    RANDOM SAVEHIST SHLVL TRY_BLOCK_ERROR TRY_BLOCK_INTERRUPT USERNAME WATCH ZSH_EVAL_CONTEXT ZSH_SUBSHELL

    BOOT_LOCK_DIR BOTS_DIR BOT_ENV_FILE BROWSER CLAUDECODE CLAUDE_BIN CLAUDE_CODE_CHILD_SESSION
    CLAUDE_CODE_SESSION_ID DISPLAY FLEET_PULSE_ESCALATION_STATE_DIR LIB_DIR PANE_SEND_LOCK_DIR STATE_DIR
    SYSCTL_BIN WAYLAND_DISPLAY

    BOOT_ADMISSION_SLOTS BOOT_ADMISSION_WAIT_MAX_S BOOT_PLUGIN_UPDATE_ONCE BOOT_PRIORITY BOT_DIR BOT_ID
    BOT_LABEL BOT_NAME BOT_SERVICE BRIDGE_HEAL_MAX_ATTEMPTS BRIEFING_SLOTS BRIEFING_SOURCES
    CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION CLAUDE_CODE_SYNC_PLUGIN_INSTALL
    CLAUDE_CONFIG_DIR CLAUDE_FLAGS CLAUDNA_HARVEST CLAUDNA_PRECOMPACT_REFLECT CLAUDNA_SESSION_SUMMARY
    CLAUDNA_STATE_DIR CLAUDNA_VERSION CLAUDOSSEUM_TENANT_ID CLAUDRON_SESSION_LOOP CLAUDRON_VAULT_PATH
    DISABLE_AUTOUPDATER DISABLE_BUG_COMMAND DISABLE_ERROR_REPORTING DISABLE_FEEDBACK_SURVEY
    FLEET_MANIFEST_SHA256 FLEET_MISSION_FILE FLEET_NAME FLEET_PLUGINS_MARKETPLACES FLEET_PLUGINS_REQUIRED
    FLEET_PLUGIN_STARTUP_POLICY FLEET_ROOT FLEET_STATE_PATH GIT_CONFIG_GLOBAL ISSUE_INTAKE_TEAM_APP
    MANAGER_TMUX MANAGER_TMUX_SOCKET MCP_TIMEOUT OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD
    OBSERVABILITY_BRIDGE_HEAL OBSERVABILITY_DISPATCH_DEADLINE
    OBSERVABILITY_PULSE_INTERVAL OBSERVABILITY_UNASSIGNED_CHECK OBSERVABILITY_UNASSIGNED_MAX_AGE
    OBSERVABILITY_UNASSIGNED_THRESHOLD RC_READY_TIMEOUT_S SERVICE_PREFIX STARTUP_PROMPT SWEEP_AUDIT_TYPES
    SWEEP_LABEL SWEEP_OWNER_BOT SWEEP_REPOS TELEGRAM_BOT_HANDLE TELEGRAM_GROUP_CHAT_ID TELEGRAM_REQUIRE_MENTION
    TELEGRAM_STATE_DIR TELEGRAM_TOKEN_ENV_NAME WORKSTREAM_LEASE_DAYS WORKSTREAM_MAX_ACTIVE
""".split())
_RESERVED_PREFIXES = ("_", "BASH", "BRIEFING_SECTIONS_", "CLAUDLOBBY_", "MODEL_STRATEGY_", "PROJECT_REPOS_",
                      "PROJECT_TIER_", "TMUX_", "XDG_")


#: How the writer names its private copy of ``.env`` beside it: ``mkstemp`` adds the rest.
_COPY = ".tmp-claudlobby-"
_COPY_NAME = re.compile(re.escape(_COPY) + r"[a-z0-9_]{8}")


def name_refusal(name: str) -> str | None:
    """Why ``name`` cannot name a key in a ``.env`` file, or None. A name outside the grammar is not repeated:
    it may be a value typed in the wrong place."""
    if not _NAME.fullmatch(name):
        return "a key's name is capital letters, digits and underscores, and does not start with a digit"
    if name in _RESERVED or name.startswith(_RESERVED_PREFIXES):
        return f"{name} is a name the computer or a bot's own settings use, so a key cannot have it"
    return None


def value_refusal(value: str) -> str | None:
    """Why ``value`` cannot be written, to follow a word for it and without any part of it, or None."""
    if "'" in value:
        return ("holds a single quote ('), which a .env line cannot hold: "
                "create another key at the provider and save that one")
    if not _VALUE.fullmatch(value):
        return ("holds something other than plain printable characters, such as a line "
                "break, a tab or an accented letter: copy it again, or create another key at the provider")
    return None


def key_line(name: str, value: str) -> str:
    """The line that is written for a key: ``export NAME='VALUE'``."""
    return f"export {name}='{value}'"


def set_key(path: Path, name: str, value: str, **how) -> None:
    """``set_keys`` for one name, with the same ``how``."""
    set_keys(path, {name: value}, **how)


def set_keys(path: Path, values: dict[str, str], *, check_only: bool = False,
             last_check: Callable[[], None] | None = None, waiting: Callable[[str], None] | None = None) -> None:
    """Replace every assignment of each name in ``values`` with one line, or append it.

    Keeps every other byte of the file, its comments and order, and creates a missing file. A new
    line goes last; when the file does not end in a newline it gets one first. An empty ``value``
    is an assignment too: it hides one from a level above. Refuses, as a ``CommandFailure``, a
    reserved name, a name or value outside the grammar, and a file whose lines for a name it
    cannot replace whole (:func:`_with_line`), naming the rule or the line and never the value.

    Replacing is one step for all the names. The new file is written beside the old one, 0600, synced
    and read back before one rename puts it in place, so when any of these fails the caller gets the
    error and the file still holds every old key. When this returns, the file holds the new ones. A
    file that is a link, or that changed since it was read, is refused.

    ``last_check`` is a caller's own check. It runs under the file's lock, right before the rename
    (or before returning, when the line is already there). Whatever it raises reaches the caller,
    with the file as it was. ``check_only`` refuses what a real call would refuse, without
    ``last_check``, and changes nothing.

    ``waiting`` is called on each try while another process holds the file's lock: the first time
    with a line that names that process, then with "". The wait has no limit of its own, and
    whatever ``waiting`` raises ends it with nothing written. Without one, the line goes to stderr.
    """
    for name, value in values.items():
        if refusal := name_refusal(name):
            raise CommandFailure("invalid_argument", refusal)
        if refusal := value_refusal(value):
            raise CommandFailure("invalid_argument", f"the value for {name} {refusal}")

    def change(before: bytes) -> bytes:
        after = before
        for name, value in values.items():
            line = key_line(name, value) + "\n"
            _with_line(before, name, line, path)  # so that a refusal gives the row that the file on disk has
            after = _with_line(after, name, line, path)
        return after

    edit(path, change, check_only=check_only, last_check=last_check, waiting=waiting)


def remove_key(path: Path, name: str, *, check_only: bool = False, last_check: Callable[[], None] | None = None,
               waiting: Callable[[str], None] | None = None) -> bool:
    """Remove every assignment of ``name``, and no other byte of the file. Returns whether there was one.

    A name that is not there, or a missing file, is nothing to do. A reserved name can be removed:
    its line may be what stops a bot. ``check_only``, ``last_check`` and ``waiting`` are ``set_keys``'s.
    """
    if not _NAME.fullmatch(name):
        raise CommandFailure("invalid_argument", name_refusal(name))
    return edit(path, lambda before: _with_line(before, name, "", path), check_only=check_only, last_check=last_check,
                waiting=waiting)


def edit(path: Path, change: Callable[[bytes], bytes], *, check_only: bool = False,
         last_check: Callable[[], None] | None = None, waiting: Callable[[str], None] | None = None) -> bool:
    """Give the ``.env`` file ``path`` the bytes ``change`` returns for its present ones (b"" for no file).
    Returns whether they differ.

    Code that changes a ``.env`` file goes through here; tests/test_env_writer.py lists what does
    not. One change runs at a time, under a lock on
    ``.env.lock`` beside the file, so two at once both land. That file holds the number of the
    process at work and stays: removing a lock file races with a process opening it. An editor takes
    no such turn, so the file is read again right before the rename, and one that changed is
    refused. Unchanged bytes are not written again, and the file's mode is still made private.
    ``last_check``, ``check_only`` and ``waiting`` are ``set_keys``'s.
    """
    refuse_unsafe_destination(path)
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise CommandFailure("conflict", f"conflict: {path.parent} is missing, or this account cannot write in it; "
                                         f"{path.name} was not changed")
    if check_only:
        if os.path.lexists(path.with_name(path.name + ".lock")):
            os.close(_open_lock(path))
        before = _present(path)
        return change(before) != before
    with _locked(path, waiting or _say_waiting):
        # What a writer that was killed left behind: none is at work while the lock is held.
        for leftover in path.parent.glob(f"{path.name}{_COPY}*"):
            if _COPY_NAME.fullmatch(leftover.name.removeprefix(path.name)):
                leftover.unlink(missing_ok=True)
        before = _present(path)
        after = change(before)

        def ready() -> None:
            if last_check is not None:
                last_check()
            refuse_unsafe_destination(path)
            if _present(path) != before:
                raise CommandFailure("conflict", f"conflict: {path} changed while it was being updated; nothing was saved",
                                     hint="run the command again")

        if after != before:
            _write_config(path, after, replace=True, prefix=path.name + _COPY, last_check=ready)
        else:
            ready()
            if path.exists():
                path.chmod(_kept_mode(path))
        return after != before


def _present(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def _say_waiting(line: str) -> None:
    if line:
        print(line, file=sys.stderr, flush=True)


def _open_lock(path: Path) -> int:
    lock = path.with_name(path.name + ".lock")
    try:
        return os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise CommandFailure("conflict", f"conflict: {lock} cannot be opened ({error.strerror}); {path.name} was not changed",
                             hint="make it an empty file this account owns, or delete it, then run the command again") from None


@contextmanager
def _locked(path: Path, waiting: Callable[[str], None]):
    fd = _open_lock(path)
    try:
        said = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the system frees it when its holder exits, however it exits
                break
            except BlockingIOError:
                holder = os.pread(fd, 20, 0).decode("ascii", "replace")
                who = f"process {holder}" if holder.isdigit() else "another process"
                waiting("" if said else f"{path.name} is being changed by {who}; waiting for it to finish")
                said = True
            time.sleep(0.2)
        os.ftruncate(fd, 0)
        os.pwrite(fd, str(os.getpid()).encode(), 0)
        try:
            yield
        finally:
            os.ftruncate(fd, 0)
    finally:
        os.close(fd)


#: What closes each quote and bracket a shell statement can open. A here-document is taken as never closed.
_CLOSERS = {"'": "'", '"': '"', "`": "`", "(": ")", "$(": ")", "${": "}", "$'": "$", "<<": "<"}


def _statements(text: str) -> Iterator[tuple[int, str, list[str], str]]:
    """Each statement of a shell file: its first row's number, its rows, its words and what it leaves open.

    A newline ends a statement, except inside a quote or a bracket, or after a backslash, ``&&``, ``||`` or
    ``|``; the last one may leave one of those open. Words keep their quotes, and a comment is none.
    """
    source = text if text.endswith("\n") or not text else text + "\n"
    closers = word = ""  # what closes each open quote and bracket, the innermost last
    words: list[str] = []
    row, start, at = 1, 0, 0
    while at < len(source):
        closer, piece = closers[-1:], source[at]
        pair = "" if source.startswith("<<<", at) or source[at - 1:at] == "<" else source[at:at + 2]
        if piece == "\\" and closer != "'":
            piece = source[at:at + 2]
        elif closer and closer != "<" and piece == ("'" if closer == "$" else closer):
            closers = closers[:-1]
        elif closer in ("'", "$"):
            pass
        elif closer != '"' and pair in _CLOSERS or pair in ("$(", "${"):
            piece, closers = pair, closers + _CLOSERS[pair]
        elif piece in '"`' or piece in "'(" and closer != '"':
            closers += _CLOSERS[piece]
        elif piece == "#" and not closer and not word:
            at = source.index("\n", at)
            continue
        elif not closer and (piece in " \t\n;&|<>)" or source.startswith("\r\n", at)):
            words += [part for part in (word, piece.strip()) if part]
            word, at = "", at + 1
            if piece == "\n" and not re.search(r"&&$|\|&?$", "".join(words[-2:])):
                yield row, text[start:at], words, ""
                row, start, words = row + source.count("\n", start, at), at, []
            continue
        word += piece.replace("\\\n", "")
        at += len(piece)
    if start < len(text):
        opened = {"": "a backslash or an operator at its end", ")": "an open bracket", "}": "an open bracket",
                  "<": "a here-document"}
        yield row, text[start:], [*words, word], opened.get(closers[:1], "an open quote")


#: After ``NAME=``: one value without a bare space, ``;``, ``|``, backtick or ``$(``, then perhaps ``;`` and a comment.
#: In ``NAME= OTHER=x`` the space ends an empty value, and ``NAME=(`` begins a list of them. No two parts here can take the
#: same text, or a long line would take very long: so a row's first ``#`` outside quotes is where the last part begins.
_ONE_VALUE = (r"""(?!\s*\(|\s+\w+\+?=)\s*(?:(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|(?!\$\()[^\s;|`'"\\#])+\s*)?"""
              r"""(?:;\s*)?(?:#.*)?\n?""")
#: A word that sets a name.
_SETS = re.compile(r"([A-Za-z_]\w*)(?:\[[^]]*\])?\+?=")
#: The words that open and close a block, wherever they stand.
_OPENS = re.compile(r"case|for|if|select|until|while|(?:\S*\(\))?\{")
_CLOSES = frozenset({"done", "esac", "fi", "}"})


def _begins(name: str) -> re.Pattern[str]:
    """What a line for ``name`` begins with, as any reader takes it."""
    return re.compile(rf"\s*(?:export\s+)?{name}\s*=")


ACCOUNT_SELECTORS = ("CLAUDE_CONFIG_DIR", "HOME")


def assignment_names(path: Path) -> set[str]:
    """Names read at startup, including an account selector the pane's shell may set."""
    if not path.is_file():
        return set()
    text = _present(path).decode("utf-8")
    begins = _begins(r"([A-Za-z_][A-Za-z0-9_]*)")
    names = {match[1] for line in text.split("\n") if (match := begins.match(line))}
    # A key saved by key_line has one literal value. Even ${HOME:=...}
    # inside its single quotes cannot set a second name.
    raw = re.sub(rf"(?m)^export {_NAME.pattern}='{_VALUE.pattern}'$", "", text).encode("utf-8")
    # The pane sources whole statements, including a second assignment on an
    # export line. Ask the writer's read-only classifier whether removing the
    # selector would change anything or be ambiguous. Never source the file.
    for selector in ACCOUNT_SELECTORS:
        if not raw.strip() or selector in names:
            continue
        try:
            if _with_line(raw, selector, "", path) != raw:
                names.add(selector)
        except CommandFailure:
            names.add(selector)
    return names


def lines_for(path: Path, name: str) -> list[str]:
    """The lines of ``path`` for ``name``, without their ends: those that ``remove_key`` takes out when it refuses none."""
    begins = _begins(name)
    return [line for line in _present(path).decode("utf-8", "surrogateescape").split("\n") if begins.match(line)]


def _with_line(before: bytes, name: str, line: str, path: Path) -> bytes:
    """``before`` with ``line`` in place of the first line that sets ``name``, without its other lines.

    A line sets ``name`` when any reader takes it so: with or without ``export``, indented, or with
    spaces around ``=``. ``line`` goes last when there is none; an empty one only removes.

    A shell reads a file by statements, while ``parse_env_file`` and :func:`read` go row by row.
    Only a row that is a whole statement of its own, with one value, is replaced or removed. Refused, with
    the row's number: any other row that begins as a line for ``name`` does, a statement that may set
    ``name`` in another way, a row that holds ``name`` in a statement of several rows, where shells may
    disagree about what ends where, and a new line after a last statement that is not finished. Nothing
    else in the file stops a change.
    """
    def refusal(row: int, what: str, hint: str) -> CommandFailure:
        return CommandFailure("conflict", f"conflict: line {row} of {path} {what}; nothing was changed",
                              hint=f"{hint}, then run the command again")

    def tangled(row: int, start: int, others: list[re.Match[str]]) -> CommandFailure:
        what = f"has {name} in it, but is not a plain {name}=VALUE line of its own"
        if others:  # a name with nothing after its = may be the end of a value, so it is not repeated
            names = [found[1] for found in others if _NAME.fullmatch(found[1]) and found.string[found.end():].strip("=")]
            return refusal(row, f"{what}: it sets {' and '.join(names) or 'another name'} too",
                           "give each name a line of its own, or put quotes around the value if it is all one")
        above = f" (line {start} above it does not end before it)" if start < row else ""
        return refusal(row, what + above, f"make it one, with quotes around a value that has spaces, or take {name} out "
                                          "of it, or delete the line")

    begins = _begins(name)
    whole = re.compile(begins.pattern + _ONE_VALUE)
    address = re.compile(begins.pattern + r"[^\s&'\"?]*\?(?!\S*&&)[^&]*&")
    sets = re.compile(rf"(?:^|\$\{{){name}(?:\[[^]]*\])?[:+]?=")
    after_list = re.compile(rf"\){name}(?:\[[^]]*\])?\+?=")  # zsh reads two names in `OTHER=(a)KEY=b`
    holds = re.compile(rf"(?<!\w){name}(?!\w)")
    after: list[str] = []
    placed, blocks, within, left = not line, 0, 0, ""
    for row, text, words, left in _statements(before.decode("utf-8", "surrogateescape")):
        blocks = max(0, blocks + sum(1 if _OPENS.fullmatch(word) else -(word in _CLOSES) for word in words))
        several = left or "\n" in text[:-1]
        plain = [re.sub(r"\$?[\"']|\\", "", word) for word in words]
        others = [] if several else [found for found in map(_SETS.match, words) if found and found[1] != name]
        if address.match(text):  # there `&b=2` is one more part of the value
            others = [found for found in others if _NAME.fullmatch(found[1])]
        if not several and not others and whole.fullmatch(text):
            within = within or (row if blocks else 0)
            if not placed:
                after.append(line)
                placed = True
            continue
        for number, one in enumerate(text.split("\n"), row):
            if several and holds.search(one) or any(map(begins.match, one.splitlines())):
                raise tangled(number, row, others)
        unquoted = [re.sub(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"", "", word) for word in words]
        if (any(map(sets.search, plain)) or any(map(after_list.search, unquoted))
                or name in plain and {"for", "printf", "read", "unset"} & set(plain)):
            raise tangled(row, row, others)
        if within and not blocks:  # the block around that line is whole: an `if`, a function
            raise tangled(within, within, [])
        after.append(text)
    if not placed:
        if left:
            raise refusal(row, f"is not finished: it has {left}, so a line added after it would become part of it",
                          "finish that line, or delete the line")
        if after and not after[-1].endswith("\n"):
            after.append("\n")
        after.append(line)
    result = "".join(after)
    if [one + "\n" for one in result.splitlines() if begins.match(one)] != ([line] if line else []):
        raise CommandFailure("internal_error", f"{path} would still set {name} on another line; nothing was changed")
    return result.encode("utf-8", "surrogateescape")


# ----------------------------------------------------------------------
# Keys that are files
# ----------------------------------------------------------------------

#: Where keys that are files live, under the data root: ``<fleet>/<NAME>.<date>-<time>``, or in the folder ``<bot>`` there.
KEY_FILES = "state/keys"
_FOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def key_file_copy(name: str) -> str:
    """What the file of a key is called while it is written, up to a random end: a save that is killed can leave it there."""
    return f".tmp-{name}-"


def set_key_file(root: Path, fleet: str, name: str, content: bytes, *, bot: str | None = None) -> Path:
    """Save a key that is a file, for the fleet or for one ``bot``, and return its path.

    Each save has a path of its own, and no older file is touched: so the variable that a bot runs with
    says which file it started with. 0600 in 0700 folders, and there whole or not at all. The bots get it
    once the variable that their program finds it through has this path (``set_key``).
    """
    if not _NAME.fullmatch(name):
        raise CommandFailure("invalid_argument", name_refusal(name))
    owners = [fleet] if bot is None else [fleet, bot]
    if not all(_FOLDER.fullmatch(owner) for owner in owners):
        raise CommandFailure("invalid_argument", "a key file belongs to a fleet or a bot, by its plain name")
    folder = root / KEY_FILES
    folder.parent.mkdir(exist_ok=True)
    for private in (folder, *(folder.joinpath(*owners[:depth]) for depth in range(1, len(owners) + 1))):
        if not os.path.lexists(private):
            private.mkdir(mode=0o700, exist_ok=True)
        info = private.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise CommandFailure("conflict", f"conflict: {private} is not a folder this account owns; nothing was saved")
        private.chmod(0o700)
    now = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    for at in count(1):
        path = folder.joinpath(*owners, f"{name}.{now}" + f"-{at}" * (at > 1))
        with suppress(CommandFailure):  # something has that name, by a save in the same second or a clock set back
            _write_config(path, content, replace=False, prefix=key_file_copy(name))
            return path
