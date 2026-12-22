"""The .env file reader and writer used across the compositor.

Hand-rolled because the .env files claudlobby reads are simple shell-style
files, not the full POSIX env-var grammar. Helpers:

  - read(path)               → parse to dict, strips `export ` prefix and quotes
  - written(path)            → each name's last line as the file holds it
  - set_key, remove_key      → change one key's lines and no other byte
  - edit(path, change)       → what set_key, remove_key and a render's empty
                               lines go through: one lock, one private atomic
                               write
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
from contextlib import contextmanager
import errno
import fcntl
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from itertools import takewhile
from pathlib import Path
from typing import NamedTuple

from .command_result import CommandFailure

_log = logging.getLogger(__name__)


def read(path: Path) -> dict[str, str]:
    """Parse a .env file into {var: value}.

    Handles both `VAR=value` and `export VAR=value` forms. Parses
    shell-quoted values via shlex.split (handles shlex.quote output like
    ``'it'"'"'s'``). Returns {} if the file doesn't exist. Lines that
    start with `#` or have no `=` are skipped silently.
    """
    return parse(path.read_text()) if path.is_file() else {}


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
    FLEET_PLUGIN_STARTUP_POLICY FLEET_ROOT FLEET_STATE_PATH GIT_CONFIG_GLOBAL MANAGER_TMUX MANAGER_TMUX_SOCKET
    MCP_TIMEOUT OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD OBSERVABILITY_BRIDGE_HEAL OBSERVABILITY_DISPATCH_DEADLINE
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


def _value_refusal(name: str, value: str) -> str | None:
    """Why ``value`` cannot be written, without any part of it, or None."""
    if "'" in value:
        return (f"the value for {name} holds a single quote ('), which a .env line cannot hold: "
                "create another key at the provider and save that one")
    if not _VALUE.fullmatch(value):
        return (f"the value for {name} holds something other than plain printable characters, such as a line "
                "break, a tab or an accented letter: copy it again, or create another key at the provider")
    return None


def key_line(name: str, value: str) -> str:
    """The line that is written for a key: ``export NAME='VALUE'``."""
    return f"export {name}='{value}'"


def set_key(path: Path, name: str, value: str, *, check_only: bool = False,
            last_check: Callable[[], None] | None = None, waiting: Callable[[str], None] | None = None) -> None:
    """Replace every assignment of ``name`` with one line, or append it.

    Keeps every other byte of the file, its comments and order, and creates a missing file. A new
    line goes last; when the file does not end in a newline it gets one first. An empty ``value``
    is an assignment too: it hides one from a level above. Refuses, as a ``CommandFailure``, a
    reserved name, a name or value outside the grammar, and a file whose lines for ``name`` it
    cannot replace whole (:func:`_with_line`), naming the rule or the line and never the value.

    Replacing is one step. The new file is written beside the old one, 0600, synced and read back
    before one rename puts it in place, so when any of these fails the caller gets the error and the
    file still holds the old key. When this returns, the file holds the new one. A file that is a
    link, or that changed since it was read, is refused.

    ``last_check`` is a caller's own check. It runs under the file's lock, right before the rename
    (or before returning, when the line is already there). Whatever it raises reaches the caller,
    with the file as it was. ``check_only`` refuses what a real call would refuse, without
    ``last_check``, and changes nothing.

    ``waiting`` is called on each try while another process holds the file's lock: the first time
    with a line that names that process, then with "". The wait has no limit of its own, and
    whatever ``waiting`` raises ends it with nothing written. Without one, the line goes to stderr.
    """
    refusal = name_refusal(name) or _value_refusal(name, value)
    if refusal is not None:
        raise CommandFailure("invalid_argument", refusal)
    line = key_line(name, value) + "\n"
    edit(path, lambda before: _with_line(before, name, line, path), check_only=check_only, last_check=last_check,
         waiting=waiting)


def remove_key(path: Path, name: str, *, check_only: bool = False,
               waiting: Callable[[str], None] | None = None) -> None:
    """Remove every assignment of ``name``, and no other byte of the file.

    A name that is not there, or a missing file, is nothing to do. A reserved name can be removed:
    its line may be what stops a bot. ``check_only`` and ``waiting`` are ``set_key``'s.
    """
    if not _NAME.fullmatch(name):
        raise CommandFailure("invalid_argument", name_refusal(name))
    edit(path, lambda before: _with_line(before, name, "", path), check_only=check_only, waiting=waiting)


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
    ``last_check``, ``check_only`` and ``waiting`` are ``set_key``'s.
    """
    refuse_unsafe_destination(path)
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise CommandFailure("conflict", f"conflict: {path.parent} is missing, or this account cannot write in it; "
                                         f"{path.name} was not changed")
    if check_only:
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


@contextmanager
def _locked(path: Path, waiting: Callable[[str], None]):
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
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


class _Statement(NamedTuple):
    """One statement of a shell file: the rows a shell reads as one."""

    row: int  # its first row's number
    text: str  # its rows as they are
    words: list[str]  # with their quotes; an operator is a word of its own, and a comment is none
    ended: bool  # False when the file ends before the statement does


_SEPARATORS = frozenset(";&|<>)")
_JOINED = re.compile(r"&&$|\|&?$")  # a statement that ends so goes on over a newline


def _statements(text: str) -> Iterator[_Statement]:
    """The statements of a shell file. A newline ends one, except inside a quote or a bracket, or after a
    backslash, ``&&``, ``||`` or ``|``."""
    words: list[str] = []
    word = piece = ""
    closers: list[str] = []  # what closes each open quote and bracket, the innermost last
    start = at = 0
    row = first = 1
    while at < len(text):
        piece, pair, closer = text[at], text[at:at + 2], closers[-1] if closers else ""
        ends = False
        if piece == "\\" and closer != "'":
            piece = pair
            word += piece if piece != "\\\n" else ""
        elif closer and piece == closer[-1]:
            closers.pop()
            word += piece
        elif closer == "'":
            word += piece
        elif pair in ("$(", "${") or pair == "$'" and closer != '"':
            piece = pair
            closers.append({"$(": ")", "${": "}", "$'": "$'"}[pair])
            word += piece
        elif piece in "\"`" or piece in "'(" and closer != '"':
            closers.append(")" if piece == "(" else piece)
            word += piece
        elif piece == "#" and (not word if not closer else closer in ")`" and word[-1] in " \t\n;&|(`"):
            piece = text[at:].partition("\n")[0]
        elif not closer and (piece in " \t\n" or piece in _SEPARATORS or pair == "\r\n"):
            words += [part for part in (word, piece if piece in _SEPARATORS else "") if part]
            word, ends = "", piece == "\n" and not _JOINED.search("".join(words[-2:]))
        else:
            word += piece
        at += len(piece)
        row += piece.count("\n")
        if ends:
            yield _Statement(first, text[start:at], words, True)
            words, start, first = [], at, row
    if start < at:
        words += [word] if word else []
        yield _Statement(first, text[start:], words, not closers and piece not in ("\\", "\\\n")
                         and not _JOINED.search("".join(words[-2:])))


_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=", re.ASCII)
_DECLARES = frozenset({"declare", "export", "local", "readonly", "typeset", "unset"})
#: The words a shell reads before a command, and how many blocks each opens.
_KEYWORDS = {"!": 0, "do": 0, "elif": 0, "else": 0, "then": 0, "time": 0,
             "case": 1, "for": 1, "if": 1, "select": 1, "until": 1, "while": 1, "{": 1,
             "done": -1, "esac": -1, "fi": -1, "}": -1}


def _effect(words: list[str], name: str) -> tuple[bool, int]:
    """Whether a statement sets or unsets ``name``, by any of its commands, and how many blocks it leaves open.

    A word that only looks like an assignment sets nothing: ``echo NAME=x``, or ``NAME=x`` before a command.
    """
    sets = re.compile(rf"{name}(?:\[[^]]*\])?\+?=")
    found, blocks, command = False, 0, []
    for word in [*words, ";"]:
        if word not in _SEPARATORS:
            command.append(word)
            continue
        while command and (command[0] in _KEYWORDS or command[0].endswith("()")):
            blocks += _KEYWORDS.get(command.pop(0), 0)
        assigned = list(takewhile(_ASSIGNMENT.match, command))
        rest = command[len(assigned):]
        if rest and rest[0] in _DECLARES:
            assigned = [re.sub(r"[\"'\\]", "", word) for word in rest[1:]]
            found |= rest[0] == "unset" and name in assigned
        elif rest:
            assigned = []
        found |= any(map(sets.match, assigned))
        command = []
    return found, blocks


def _alone(words: list[str], name: str) -> bool:
    """Whether a statement that begins by setting ``name`` does nothing else. A last ``;`` is nothing."""
    words = words[1:] if words[0] == "export" else words
    if words[0] == name:  # NAME = VALUE, which `read` takes
        size = 3 if words[1:2] == ["="] else 2
        words = ["".join(words[:size]), *words[size:]]
    return words[0].startswith(name + "=") and words[1:] in ([], [";"])


def _with_line(before: bytes, name: str, line: str, path: Path) -> bytes:
    """``before`` with ``line`` in place of the first line that sets ``name``, without its other lines.

    A line sets ``name`` when any reader takes it so: with or without ``export``, indented, or with
    spaces around ``=``. ``line`` goes last when there is none; an empty one only removes. The file
    is read as a shell reads it, so a row inside another name's value sets nothing and stays.

    Refused, with the line's number: a statement that sets ``name`` in any other way or with
    anything besides, since replacing it would lose the rest and leaving it would let it win; a value
    that runs over several lines; and a new line after a last one that is not finished, which would
    become part of that one. Nothing else in the file stops a change.
    """
    def refusal(row: int, what: str, hint: str) -> CommandFailure:
        return CommandFailure("conflict", f"conflict: line {row} of {path} {what}; nothing was changed",
                              hint=f"{hint}, then run the command again")

    def tangled(row: int) -> CommandFailure:
        return refusal(row, f"changes {name}, but not as a plain {name}=VALUE line of its own",
                       f"make it one, with quotes around a value that has spaces, or take {name} out of it")

    begins = re.compile(rf"\s*(?:export\s+)?{name}\s*=", re.ASCII)
    after: list[str] = []
    placed, blocks, within = not line, 0, 0
    row, ended = 0, True
    for row, text, words, ended in _statements(before.decode("latin-1")):  # one character for each byte
        found, opened = _effect(words, name)
        blocks = max(0, blocks + opened)
        if not begins.match(text):
            if found:
                raise tangled(row)
            if within and not blocks:  # the block around that line is whole: an `if`, a function
                raise tangled(within)
            after.append(text)
            continue
        if not ended or "\n" in text[:-1]:
            raise refusal(row, f"starts a value for {name} that does not end on that line",
                          "put the whole value on one line")
        if not _alone(words, name):
            raise tangled(row)
        within = within or (row if blocks else 0)
        if not placed:
            after.append(line)
            placed = True
    if not placed:
        if not ended:
            raise refusal(row, "is not finished (a quote that is never closed, or a backslash at the end), so a line "
                               "added after it would become part of it", "finish that line")
        if after and not after[-1].endswith("\n"):
            after.append("\n")
        after.append(line)
    return "".join(after).encode("latin-1")


# ----------------------------------------------------------------------
# Keys that are files
# ----------------------------------------------------------------------

#: Where keys that are files live, under the data root: ``<fleet>/<NAME>``, or ``<fleet>/<bot>/<NAME>``.
KEY_FILES = "state/keys"
_FOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def set_key_file(root: Path, fleet: str, name: str, content: bytes, *, bot: str | None = None) -> Path:
    """Save a key that is a file, for the fleet or for one ``bot``, and return its path.

    0600 in 0700 folders, replaced in one step as ``set_key`` replaces a line. A service whose own
    program finds its file through a variable also needs that variable saved once, with this path,
    through ``set_key``.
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
    path = folder.joinpath(*owners, name)
    refuse_unsafe_destination(path)
    _write_config(path, content, replace=True, prefix=".tmp-")
    return path
