"""Change keys, and say which bots run with the new ones (#3401).

The one operation behind every door that changes a key. Its order is fixed:
the changes, their test, a summary, the owner's yes, then the save. Nothing here
prints or asks. Each step returns what there is to show, and the door shows it
and brings the answers back:

    changes = begin_set(root=, fleet=, names=, bot=)
                                               what the save would touch, for the
                                               whole fleet or for one bot, with a
                                               ``KeyChange`` for each name; it
                                               refuses what could not be saved
    change.take(value)                         the value to save for that one
    changes.drop(change)                       or none, so that one stays as it is
    changes.lacks()                            the other values that a test needs
    changes.test()                             the providers' answers, unsaved
    changes.choices()                          the other values they gave to choose from
    changes.save()                             all saved, or raises with nothing changed
    changes.record()                           what is recorded and told about them
    changes.look()                             what each running bot has, now
    changes.restart(bot)                       one bot, on a yes for that bot

One key is a list of one. ``key_removal`` takes a key away in the same order, on
the same classes.

The bots are those of the applied configuration, as the hourly key check reads
them. What a running bot has of the key is looked at in its session
(`session_environment`) and never worked out from its files. A Claude settings
file with a value for the name wins over the session, so that bot has a value of
its own. A connector file can give a connector a value the session does not have
either: the search for the old key in the files a bot starts from covers it.

A key can be a file, and what the bots get is its path (``KeyFileChange``). Each
file that is saved here has a path of its own, so the path that a running bot has
says which file it started with, whatever the clock of either says. A file is known
by what it is (``KeyFiles``), however it is named, and a private key by its public
half (``_private_keys``), as far as `openssl` can open it.

A value is held in memory only: no result, error, record or argument carries any
part of it, its length or its hash.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, suppress
import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import errno
from functools import lru_cache, reduce
import io
import json
from operator import or_
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
from time import monotonic
from typing import Any, Callable, NamedTuple
import unicodedata
from urllib.parse import unquote

from . import connectors, dotenv, env_tiers, key_addresses, key_problems, leave_alone, session_environment, stop_request
from .command_result import CommandFailure
from .config import TELEGRAM_PLUGIN_TOKEN_VAR, telegram_channel_rel, telegram_handle
from .credentials import DeclarationsUnreadable, declared_and_resolved, shown_address, shown_ending, unset
from .key_checks import (_ALIKE, _HOME, CHANNEL_TOKEN_FILE, Answer, FleetCheck, FleetPlan, _gh_token, _may_set,
                         _may_set_at_all, _openssl, _set_unseen, ask, channel_token, plan_fleet)
from .operation_context import resolve_operation_scope
from .paths import managed_settings_path
from .reference_hints import APPLY_SETTINGS

SOURCE = "connector-keys"

#: What a running bot was seen to have of the key, or why nothing was seen.
NEW, OLD, OWN, ANOTHER, NONE = "new", "old", "own", "another", "none"
UNSEEN, STOPPED = "not_known", "not_running"
#: Where a bot's own value comes from when it is neither its ``.env`` nor its part of fleet.yaml.
SETTINGS = "settings"
#: The places that win over the levels every bot of a fleet reads, where a line is the bot's own.
OF_A_BOT = ("bot", *env_tiers.IN_FLEET_YAML, SETTINGS)
#: The files of Claude's own that can give a connector a value. A connector has it from its start on, as its bot does.
_CLAUDES = ("settings.json", "settings.local.json", "managed-settings.json", ".claude.json", ".config.json")
#: Those with what Claude remembers of an account too, such as the folders a person worked in, which gives a bot nothing.
_OF_THE_ACCOUNT = (".claude.json", ".config.json")
#: No more than this of a provider's own name for something is shown, so that what stands behind it stays on its line.
_NAME = 40
#: A session that does not answer in this time was not seen. It is there for one that hangs.
_LOOK_S = 60.0
#: A key shorter than this, as in ``credentials.shown_ending``, can be in another text by chance.
_FINDABLE = 12
#: The value on a line that gives one name a value, in a level file, ``bot.conf`` or a JSON file, without its quotes.
#: What stands before it may be part of a key, so it has no use here. A comment behind it goes in ``_lines_with``.
_VALUE = re.compile(r"\s*(?:export\s+)?[A-Za-z_]\w*\s*[=:](.*)")
#: A text in quotes in a JSON file. No pattern here has a repeat in a repeat that can take the same text in two ways: on a
#: long line with a quote left open that would not end.
_STRING = re.compile(r'\\.|"([^"\\]*(?:\\.[^"\\]*)*)"')
#: Linux gives a program no longer NAME=VALUE than this, its end included (MAX_ARG_STRLEN).
_LONGEST = 128 * 1024
#: And opens no file by a longer path (PATH_MAX), nor does macOS.
_LONGEST_PATH = 4096
#: What stands between two rows of five hyphens before a private key's text, and what no such text is without.
_PRIVATE = re.compile(r"BEGIN [A-Z ]{0,40}PRIVATE KEY")
_A_KEY = re.compile(r"[A-Za-z0-9+/]{30}")
#: How a private key begins that is saved as bytes, in what those are as text.
_IN_BYTES = re.compile("0(?:\N{REPLACEMENT CHARACTER}|.\x02\x01)", re.S)
#: A whole path in a text, up to what a shell or a setting takes apart.
_PATHS = re.compile(r"""(?<![\w./~}\\])(?:~|\$HOME|\$\{HOME\})?/[^\s;&|()<>"'=:,\[\]{}?*$`\\]*""")
#: What a shell takes a line apart in: what ends a word, a part in quotes, what a backslash keeps, and the rest.
_PIECES = re.compile(r"""([\s;&|()<>]+)|'([^']*)'|"([^"\\]*(?:\\.[^"\\]*)*)"|\\(.)|([^\s;&|()<>'"\\]+|.)""", re.S)
#: What a shell runs, which can read any file.
_RUNS = re.compile(r"[$<]\((?!\()|`|\beval\b")
#: What it reads itself: behind a ``.`` or a ``source`` where a command can begin, and behind ``<``.
_READS = re.compile(r"""(?:(?:^|[;&|({!`\n]|\s['"])[ \t]*|\b(?:then|do|else|elif|if|while|until|builtin|command)\s+)\\?(?:\.|source)\s+"""
                    r"""([^\s;&|)]+)|(?<!<)<(?![<(&])\s*([^\s;&|)]+)""")
#: No file of variables or of Claude's is longer, and no file that a variable names and that holds a key.
_A_START_FILE, _A_NAMED_FILE = 16 * 1024 * 1024, 1024 * 1024
#: What Claude and `gh` sign in with when a session has it, whatever its bot declares.
_SIGN_INS = frozenset({"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"})
#: What GitHub's tokens look like, and what Telegram's do.
_GITHUBS = re.compile(r"(?:gh[a-z]|github_pat)_\w+|[0-9a-f]{40}")
_TELEGRAMS = re.compile(r"\d+:[\w-]{20,}")


def why_again(name: str, value: str) -> str | None:
    """Why ``value`` cannot be saved, to follow "What you typed", or None. It is asked for again because nothing here
    changes a value: not the space, nor the path, that a person did not mean."""
    if "\n" in value:
        return "is more than one line, and only one can be saved"
    ends = " and ".join(word for word, end in (("begins", value[:1]), ("ends", value[-1:])) if end == " ")
    if ends:
        return f"{ends} with a space, which no provider accepts in a key"
    if name.endswith("_PATH") and value and not value.startswith("/"):
        return "is not a file's whole path: a bot takes it as it stands, so it has to begin with /"
    if len(f"{name}={value}") >= _LONGEST:
        return "is longer than a bot's program can be given"
    return dotenv.value_refusal(value)


def _names_a_key(name: str, declared) -> bool:
    """Whether ``name`` holds a key, which its provider can delete. ``secret`` alone says that nobody signs in
    without it, and that is so for an app's number, a user's name and a key file's path too."""
    if name == TELEGRAM_PLUGIN_TOKEN_VAR:  # which a plain Telegram bot declares nowhere
        return True
    return bool(declared) and all(need.secret for need in declared) and not name.endswith(("_PATH", "_ID", "_USER"))


def _is_open(paths, declared) -> bool:
    """Whether a person may be shown all of the value of a name: every service that asks for it ships with Claudlobby
    and says that it is no secret. A connector of a team's own that does not say what it is may just have left it out."""
    return bool(declared) and all(
        not need.secret and getattr(connectors.of_origin(paths, need.origin), "shipped", False) for need in declared)


def _bare(text: str) -> str:
    """``text`` without what a shell takes away: quotes and backslashes, also in the middle of a value."""
    return re.sub(r"\\\n|[\"'\\]", "", text)


def _together(text: str) -> str:
    """``text`` without its line breaks, which differ between a file and a variable, and without quotes."""
    return re.sub(r"\\[nr]|[\\\s\"']", "", text)


def _no_comments(text: str) -> str:
    """``text`` with an empty line for each that is a comment."""
    return "\n".join("" if line.lstrip().startswith("#") else line for line in text.split("\n"))


@lru_cache(maxsize=256)
def _public_half(mark: str, key: str) -> bytes | None:
    """The public half of a private key, which is the same in whatever form that key is saved. None when it cannot be told,
    as for one with a passphrase."""
    if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", key):
        return None
    lines = [f"-----{mark}-----", *re.findall(".{1,64}", key), f"-----{mark.replace('BEGIN', 'END')}-----", ""]
    return _openssl(["pkey", "-pubout", "-outform", "DER"], "\n".join(lines).encode(), "it")[0] or None


def _private_keys(text: str) -> dict[bytes | str, tuple[int, str]]:
    """Each private key in ``text`` that is in no comment, with the line that it begins in and as a text to look for: by its
    public half, or by its text when that cannot be told."""
    if _IN_BYTES.match(text):
        return {text.strip(): (1, text.strip())}
    if "PRIVATE KEY-----" not in text:
        return {}
    found, parts, line = {}, _no_comments(text).split("-----"), 1
    for mark, inside, end in zip(parts, parts[1:], parts[2:]):
        line += mark.count("\n")
        if _PRIVATE.fullmatch(mark) and _A_KEY.search(inside):
            key = _together(inside)
            found.setdefault(_public_half(mark, key) or key, (line, f"-----{mark}-----{key}-----{end}-----"))
    return found


def _is_told(one: bytes | str) -> bool:
    """Whether one of ``_private_keys`` can be told from every other, in whatever form that is saved."""
    return isinstance(one, bytes)


class _Sought(NamedTuple):
    """A key as what to look for in a text."""

    #: All of it, without what a shell takes away.
    bare: str
    #: The private keys in it, and the characters of each between its marks, which some settings take without those.
    private: frozenset[bytes | str]
    unmarked: tuple[str, ...]


@lru_cache(maxsize=256)
def _sought(key: str) -> _Sought:
    """Worked out once, since a key can be a whole file, and is looked for in each variable of each bot."""
    private = _private_keys(key)
    return _Sought(_bare(key), frozenset(private), tuple(
        body for _line, one in private.values() for body in one.split("-----")[2:3]))


def _all_private(keys) -> set[bytes | str]:
    return set().union(*(_sought(key).private for key in keys))


def _has_one(keys, text: str, is_key: bool) -> bool:
    """Whether ``text`` is one of ``keys``, as it stands or percent-encoded. It is enough that it holds a key, when
    that is long enough not to be there by chance, or is the password in an address."""
    forms, sought = {_bare(text), _bare(unquote(text))}, [_sought(key) for key in keys]
    if any(one.bare == form or is_key and len(one.bare) < len(form) and (
            len(one.bare) >= _FINDABLE and one.bare in form or f":{one.bare}@" in form)
           for one in sought if one.bare for form in forms):
        return True
    if not is_key or not any(one.private for one in sought):
        return False
    return not _all_private(keys).isdisjoint(_private_keys(text)) or any(
        body in text for text in (_together(text),) for one in sought for body in one.unmarked)


def _private_in(old, new, text: str) -> tuple[list[int], bool]:
    """The lines that an old private key begins in, outside a comment. And, when there is none, whether ``text`` has a private
    key besides ``new`` that may be such a one: that is so when openssl cannot open it, as with a passphrase."""
    if not (theirs := _all_private(old)):
        return [], False
    here = _private_keys(text)
    if lines := [at for one, (at, _key) in here.items() if one in theirs]:
        return lines, False
    rows = _no_comments(text).split("\n")
    whole = _together("\n".join(rows))
    for body in (body for key in old for body in _sought(key).unmarked if body in whole):
        left = whole.index(body)
        for at, row in enumerate(rows, 1):
            left -= len(_together(row))
            if left < 0:
                return [at], False
    return [], not all(map(_is_told, here.keys() - _all_private(new)))


@dataclass(frozen=True)
class Seen:
    """What one look saw of one bot, the names under which it has an old key, and the files with one that those lead to
    besides the key's own. No value."""

    has: str
    old_in: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class KeyFiles:
    """Files that an old key is in, and what tells one of them wherever it is named: the path that it had, the one that this
    led to, and the file itself, as they were when it was looked at. One that is moved or deleted since is told all the same,
    a deleted one by its path alone once a file was written with its number (``before``)."""

    names: frozenset[str] = frozenset()
    ids: frozenset[tuple[int, int]] = frozenset()

    @classmethod
    def at(cls, path: str | Path) -> KeyFiles:
        try:
            found = os.stat(path)
            return cls(frozenset({str(path), os.path.realpath(path)}), frozenset({(found.st_dev, found.st_ino)}))
        except (OSError, ValueError):
            return cls(frozenset({str(path)}))

    def __or__(self, others: KeyFiles) -> KeyFiles:
        return KeyFiles(self.names | others.names, self.ids | others.ids)

    def before(self, made: KeyFiles) -> KeyFiles:
        """The same ones, now that ``made`` were written. A number of theirs is no old file's any more: the disk gives a deleted
        file's to a new one, and one that is only moved still has its own."""
        return KeyFiles(self.names, self.ids - made.ids)

    def has(self, path: Path) -> bool:
        """Whether ``path`` is one of them, or a folder with one that is its ``.env``."""
        path = path / CHANNEL_TOKEN_FILE if os.path.isdir(path) else path
        if str(path) in self.names or os.path.realpath(path) in self.names:
            return True
        try:
            found = os.stat(path)
        except OSError:
            return False
        return (found.st_dev, found.st_ino) in self.ids

    def named_by(self, text: str, folder: Path | None = None) -> bool:
        """Whether ``text`` names one of them, in any characters that a path can have. ``folder`` is the one that it begins
        at when it is a path, but no whole one."""
        return bool(self.names) and (
            any(name in form and re.search(rf"(?:^|[^\w./~}}$\\-])(?:--?\w+)?{re.escape(name)}(?![\w./-])", form)
                for form in {text, _bare(text), unquote(text)} for name in self.names)
            or any(map(self.has, [*_paths(text), *_from(folder, text)])))

    def may_be_meant_by(self, text: str, begins=()) -> bool:
        """Whether ``text`` has the own name of one of them, but in no web address and no path to another file, a whole one or
        from one of the folders ``begins`` on: where it begins, such as in a container, is not told. A name that is a mere word
        has to stand in a path."""
        own = {os.path.basename(name) for name in self.names} - {""}
        text = re.sub(r"https?://\S*", " ", _bare(unquote(text)))
        others = {str(path): path for path in _paths(text)} | {
            os.path.relpath(path, folder): path for folder in begins for path in _from(folder, text)}
        for written, path in others.items():
            text = text.replace(written, " ") if path.name in own and path.exists() else text
        before = {name: "(?<=/)" if name.isalpha() else r"(?<![\w.-])" for name in own}
        return any(name in text and re.search(rf"{before[name]}{re.escape(name)}(?![\w-]|\.\w)", text) for name in own)


def what_it_has(  # noqa: PLR0913
        variables: dict[str, str], name: str, value: str, old, is_key: bool, own: str | None = None,
        holding: dict[str, KeyFiles] | None = None, folder: Path | None = None) -> Seen:
    """What a session with ``variables`` has of ``name``, of which ``value`` is the new one and ``own`` what the bot's
    own file gives. Only a key is looked for under every other name too: another value, such as a number, can be the
    same there by chance. ``holding`` are the files that an old key is in, and naming one is having it. ``folder`` is the one
    that the session runs in."""
    old_in, files = [], set()
    for one, text in variables.items():
        if text and (is_key or one == name):
            leads = {path for path, file in (holding or {}).items() if file.named_by(text, folder)}
            files |= leads
            if leads or _has_one(old, text, is_key):
                old_in.append(one)
    has = variables.get(name)
    return Seen(NONE if not has else NEW if has == value else OLD if name in old_in else OWN if has == own else ANOTHER,
                tuple(sorted(old_in)), tuple(sorted(files - {""})))


def _line_that(does: Callable[[str], bool], path: Path) -> tuple[int, str] | None:
    """The first line of ``path`` that is no comment and ``does``, with its number. Of a JSON file it is a text in it that gives
    something."""
    try:
        text = _text(path)
    except OSError:
        return None  # ``written_in`` says so
    settings = _json(text) if path.suffix == ".json" else None
    if not isinstance(settings, (dict, list)):
        return next(((at, line) for at, line in _lines(text) if does(line)), None)
    one = next((one for _name, one in _given_in(settings, path.name not in _OF_THE_ACCOUNT) if does(one)), None)
    if one is None:
        return None
    begins = max(text.find(json.dumps(one, ensure_ascii=ascii)[1:-1]) for ascii in (True, False))
    return text.count("\n", 0, max(begins, 0)) + 1, one


def _lines_with(old, text: str, is_key: bool) -> list[int]:
    """The numbers of the lines of ``text`` that have an old key and are no comment. A shell reads a line that ends
    in a backslash and the next as one, so when no line has it, those are looked at as one."""
    keys = [one.bare for one in map(_sought, old) if one.bare]

    def there(text: str) -> bool:  # first, since a file can be large and what follows is slow
        forms = _bare(text), _bare(unquote(text))
        return any(key in form for key in keys for form in forms)

    if not there(text):
        return []

    def has(line: str) -> bool:
        if line.lstrip().startswith("#") and _bare(line.strip()) not in keys or not there(line):
            return False
        value = _VALUE.fullmatch(_bare(line))
        value = [re.split(r"\s#", value[1], maxsplit=1)[0].strip().rstrip(",;")] if value else []
        parts = [line.strip(), *filter(None, _STRING.findall(line)), *value]
        return any(_has_one(old, one, is_key) for one in parts)

    found = [at for at, line in enumerate(text.split("\n"), 1) if has(line)]
    if not found:
        found = [at for at, line in _lines(text) if has(line)]
    if not found and is_key:  # one that goes over many lines itself
        found = [form.count("\n", 0, form.find(key)) + 1 for form in (_bare(text),) for key in keys if "\n" in key and key in form]
    return found


def _text(path: Path, longest: int = _A_START_FILE) -> str:
    """The text of a plain file, as a shell takes it."""
    return read_file(path, longest).decode(errors="replace")


def read_file(path: Path, longest: int = _A_NAMED_FILE) -> bytes:
    """What is in a plain file, also behind a link. What else stands there, such as a pipe, raises ``OSError`` and is not
    waited for."""
    def fits(found: os.stat_result) -> None:
        if not stat.S_ISREG(found.st_mode):
            raise OSError(errno.EINVAL, "it is no plain file")
        if found.st_size > longest:
            raise OSError(errno.EFBIG, "it is too large")

    fits(os.stat(path))  # first, since a device can do something when it is opened
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
        fits(os.fstat(stream.fileno()))
        return stream.read(longest)


def written_in(  # noqa: PLR0913
        files, old, is_key: bool, longest: int = _A_START_FILE, new=()) -> tuple[list[tuple[Path, int]], list[Path], list[Path]]:
    """Where an old key stands as text in ``files``, outside a comment: each file with the number of the line, and
    nothing of its text, which may be part of a key. And the files that could not be read, and those with a private key that
    is none of ``new`` and may be an old one (``_private_in``)."""
    found, unreadable, closed = [], [], []
    for path in files:
        try:
            text = _text(path, longest)
        except OSError as exc:
            if not isinstance(exc, (FileNotFoundError, NotADirectoryError)) or _leads_nowhere(path):
                unreadable.append(path)
            continue
        lines = _lines_with(old, text, is_key)
        if not lines and is_key:
            lines, may_be = _private_in(old, new, text)  # each goes over many lines
            closed += [path] * may_be
        found += [(path, at) for at in lines]
    return found, unreadable, closed


def _holds_no_key(path: Path) -> bool:
    """Whether it is nothing that somebody keeps a key in: a program that is too large to be looked in, a socket or a device."""
    try:
        found = os.stat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(found.st_mode) or stat.S_ISCHR(found.st_mode) or (
        stat.S_ISREG(found.st_mode) and bool(found.st_mode & 0o111) and found.st_size > _A_NAMED_FILE)


def named_in(files: dict, given=(), sessions=()) -> tuple[dict[Path, set[Path]], list[str]]:
    """The files that are found named in one of ``files`` by a whole path, as a private key's file is, each with those that
    name it. Of a folder it is the ``.env`` in there. And, in words, each place that names or reads a file which its text does
    not tell, or which is in a closed folder: nothing is run to find that out, and nothing is said of a text but what is there
    by that name. Each of ``files`` has the folders of the bots that start from it, where a path can begin that is no whole
    one. ``given`` has variables from elsewhere, by the place that they are in, which so names a file too, and ``sessions``
    those of running bots, in which no shell has anything left to fill in, both with the folder of their bot. A file that only
    a session names is here with nothing that does."""
    named, untold, known = {}, [], {os.path.realpath(path) for path in files}

    def look(where: str, texts, by: set, tell: bool = True, folders=()) -> None:  # noqa: PLR0913
        for name, text in texts:
            for path in (*_paths(text), *(path for folder in folders for path in _from(folder, text))):
                path = path / CHANNEL_TOKEN_FILE if os.path.isdir(path) else path
                there = _there(path)
                if there is None or path == Path(os.devnull) or os.path.realpath(path) in known:
                    continue
                if there == path:
                    named.setdefault(path, set()).update(by)
                else:
                    untold.append(f"the file that {where} names in {there}, which this account cannot look into")
            if tell and (_not_told(name, text) if name else _reads_untold(text)):
                untold.append(f"what {where} names or reads, since its text does not tell which file that is")

    for path in files:
        try:
            text = _text(path)
        except OSError:
            continue  # ``written_in`` says so
        if path.suffix == ".json":
            if text.strip():
                look(f"a variable or a command in {path}", _given_in(_json(text), path.name not in _OF_THE_ACCOUNT), {path},
                     folders=files[path])
            continue
        for at, line in _lines(text):
            # No shell reads a secret file, and what this program itself writes in ``bot.conf`` has its own variables in it, and
            # those of ``given``.
            look(f"line {at} of {path}", [("", line)], {path}, path.name == CHANNEL_TOKEN_FILE,
                 () if path.name == "bot.conf" else files[path])
    for where, variables, folder in given:
        look(where, [(name, str(value)) for name, value in variables.items()], {where}, folders=[folder])
    for who, variables, folder in sessions:
        look(f"a variable of {who}", variables.items(), set(), tell=False, folders=[folder])
    return named, list(dict.fromkeys(untold))


def _lines(text: str):
    """The lines that are no comment, as a shell takes them, each with the number that it begins with: one that ends in a
    backslash goes on."""
    begins, parts = 0, []
    for at, line in enumerate(text.split("\n"), 1):
        if parts or not line.lstrip().startswith("#"):
            begins = begins if parts else at
            parts.append(line)
            if not line.endswith("\\"):
                yield begins, "".join([*(one[:-1] for one in parts[:-1]), line])
                parts = []
    if parts:
        yield begins, "".join(one[:-1] for one in parts)


def _paths(text: str) -> list[Path]:
    """The whole paths in ``text``, whatever stands around them, as far as that can be told: each up to what a shell or a
    setting takes apart, and, since one can have spaces, up to the end of its word and of the text too. An address has them
    percent-encoded."""
    found = []
    for form in dict.fromkeys((text, unquote(text))):
        found += [one[0] for one in _PATHS.finditer(form)]
        found += [word[begins.start():] for word in (form, *_words(form)) if (begins := _PATHS.search(word))]
    return [path for one in dict.fromkeys(found) if (path := _whole(one.rstrip("}")))]


def _from(folder: Path | None, text: str) -> list[Path]:
    """The paths that ``text``, or a word or a value in it, is from ``folder`` on, where a bot runs, when it is no whole one."""
    if folder is None:
        return []
    there = _names_in(folder)
    return [folder / one for begins, one in _parts(text) if there is None or begins in there]


@lru_cache(maxsize=1024)
def _parts(text: str) -> list[tuple[str, str]]:
    """What in ``text`` can be a path that is no whole one, each with the name that it begins with (``_folded``)."""
    parts = (text, *(word.partition("=")[2] or word for word in _words(text)),
             *re.split(r"[\s;&|()<>\"'=:,@\[\]{}]+", f"{text} {unquote(text)}"))
    return [(_folded(one.split("/", 1)[0]), one) for one in dict.fromkeys(parts)
            if one and not one.startswith("/") and "\0" not in one and len(one) < _LONGEST_PATH]


@lru_cache(maxsize=1024)
def _names_in(folder: Path) -> frozenset[str] | None:
    """What a path that begins in ``folder`` can begin with, at the time of this look (``KeyChange._see``): most words are the
    name of nothing there, and a text with many words can be one of many bots. None when it can be anything, since the folder
    can be entered but not listed."""
    try:
        return frozenset(map(_folded, (*os.listdir(folder), ".", "..")))
    except OSError:
        return None if os.access(folder, os.X_OK) else frozenset()


def _folded(name: str) -> str:
    """``name`` as macOS tells names apart, which then says itself whether it is there."""
    return unicodedata.normalize("NFC", name).casefold()


def _words(text: str):
    """The words of a shell's line, without their quotes."""
    word = []
    for piece in _PIECES.finditer(text):
        if piece[1]:
            yield "".join(word)
            word = []
        else:
            word.append(piece[piece.lastindex])
    yield "".join(word)


def _reads_untold(line: str) -> bool:
    """Whether a shell's line reads a file, or puts one in a variable, which its text does not tell."""
    return bool(_RUNS.search(re.sub("'[^']*'", "", line))) or any(
        _whole((one[1] or one[2]).strip("\"'")) is None for one in _READS.finditer(line)) or any(
        _not_told(name, value) for name, sign, value in (word.partition("=") for word in _words(line))
        if sign and re.fullmatch(r"[A-Za-z_]\w*", name))


def _json(text: str):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _given_in(settings, everything: bool):
    """Each text in a JSON file of Claude's that gives a bot something, with its name when it is a variable. When not
    ``everything`` does, that is what an ``env`` has, all of a connector, and a setting that is one text, such as a command
    that prints a key. Of what is no JSON, which Claude may read all the same, nothing is told: that is a command without an
    end here."""
    if not isinstance(settings, (dict, list)):
        yield "", "$("
        return
    left = [(settings, True)]
    while left:  # and no function in itself, since a file can go deeper than those can
        values, gives = left.pop()
        for name, value in values.items() if isinstance(values, dict) else (("", one) for one in values):
            if name.startswith("deny") and isinstance(value, list):  # what a bot may not use
                continue
            if isinstance(value, str) and gives:
                yield "", value
            elif name == "env" and isinstance(value, dict):
                yield from ((one, text) for one, text in value.items() if isinstance(text, str))
            elif isinstance(value, (dict, list)):
                left.append((value, everything or name == "mcpServers" or gives and values is not settings))


def _whole(text: str) -> Path | None:
    """The path that ``text`` is, when it is a whole one and nothing in it is a shell's to fill in."""
    text = re.sub(r"^(?:~|\$HOME|\$\{HOME\})(?=/)", lambda _: str(Path.home()), text)
    if not text.startswith("/") or len(text) > _LONGEST_PATH or re.search(r"[$`*?\n\0\ud800-\udfff]", text):
        return None  # the last are halves of characters, which JSON can have and no file's name
    return Path(text)


def _not_told(name: str, value: str) -> bool:
    """Whether the variable names a file, but not by its whole path. The value of another variable stands elsewhere."""
    value = re.sub(r"\$HOME\b|\$\{HOME\}", lambda _: str(Path.home()), value)
    value = re.sub(r"\$\{\w+:?[-=]([^${}]*)\}", r"\1", value)  # what it is where that other one has none
    untold = [part for part in value.split(":") if _whole(part) is None and not re.fullmatch(r"\$\w+|\$\{\w+\}|", part)]
    return bool(untold) and _whole(value) is None and (name.endswith(("_PATH", "_FILE", "KEYFILE", "_CREDENTIALS")) or any(
        re.match(r"\$.*/|/(?!/)|\.\.?/.*[$*?`]", part) for part in untold))


def _leads_nowhere(path: Path) -> bool:
    """Whether it is, or is behind, a link to what is not there now, such as a folder on a disk that is away."""
    return any(os.path.islink(one) and not os.path.exists(one) for one in (path, *path.parents))


def _there(path: Path) -> Path | None:
    """``path`` when it is there, None when it is not, and when this account cannot tell, the last folder on the way that is:
    the rest may be no name of a file, but anything that stands behind one in a text, a key too."""
    try:
        os.lstat(path)
        return path
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)) and not _leads_nowhere(path) or (
                exc.errno == errno.ENAMETOOLONG):
            return None
    return next(filter(os.path.lexists, path.parents), None)


class Reader(NamedTuple):
    """One who gets a value from a file that every team of the installation reads, but is of another team."""

    #: "dan of others", or "the team others" where its bots' keys are not known.
    who: str
    #: The team and the bot, or None then.
    at: tuple[str, str] | None = None
    #: What the bot needs it for, or why that is not known.
    why: str = ""


def _channel_file(bot) -> Path:
    """The ``.env`` in the folder of a Telegram bot's channel, which that reads its token from."""
    return Path.home() / telegram_channel_rel(telegram_handle(bot)) / CHANNEL_TOKEN_FILE


def _settings_files(bot, fleet, paths) -> list[Path]:
    """The Claude settings files of a bot, the one that wins last."""
    from .composer import account_settings_path

    folder, managed = paths.bot_runtime(bot.bot_id) / ".claude", managed_settings_path()
    return [account_settings_path(bot, fleet, paths), folder / "settings.json", folder / "settings.local.json",
            *([managed] if managed else [])]


def _account_files(bot, fleet, paths) -> list[Path]:
    """The files a bot's Claude account can have connectors of its own in, by the rule of ``claude_config_json`` in
    ``lib-common.sh``: ``.config.json``, the older one, and ``.claude.json``, both in the account's folder. For
    ``~/.claude`` the second is in the home folder instead when the bot is given no folder, so both are looked in."""
    from .composer import account_settings_path

    folder = account_settings_path(bot, fleet, paths).parent
    return [folder / ".config.json", folder / ".claude.json",
            *([Path.home() / ".claude.json"] if folder == Path.home() / ".claude" else [])]


def _settings_env(path: Path) -> dict:
    """The variables that a Claude settings file gives, or none when Claude cannot read them there either."""
    try:
        given = _json(_text(path))["env"]
    except (OSError, LookupError, TypeError):
        return {}
    return given if isinstance(given, dict) else {}


def start_files(contexts) -> dict[Path, list[Path]]:
    """Every file the bots of these teams start from that can hold a key: the ``.env`` levels, ``bot.conf``, the
    files that `secret_files:` hands to a bot, the folder of a Telegram channel, that of the one who sends the alerts, and
    the files of Claude's that can give a connector a variable. And this account's settings of a GitHub App
    (``github_app_conf_path`` in ``lib-common.sh``), which name the file of its key for what runs without a bot's variables.
    Each with the folders of the bots that start from it."""
    found = {Path(os.environ.get("CLAUDLOBBY_GITHUB_APP_CONF") or Path.home() / ".config/claudlobby/github-app.conf"): []}
    for context in contexts:
        pulse = context.fleet.fleet_pulse
        for bot in context.fleet.bots:
            for path in _files_of(context, bot):
                found.setdefault(path, []).append(context.paths.bot_runtime(bot))
        if pulse is not None and pulse.escalation_state_dir:
            found.setdefault(Path(pulse.escalation_state_dir).expanduser() / CHANNEL_TOKEN_FILE, [])
    return found


def _env_of(context, name: str) -> str:
    """The variables that fleet.yaml gives one bot, in words."""
    return f"the {env_tiers.place('env', name, context.paths.fleet_yaml)}"


def _files_of(context, name: str) -> list[Path]:
    """Those of them that one bot starts from."""
    paths, fleet, bot, folder = context.paths, context.fleet, context.fleet.bots[name], context.paths.bot_runtime(name)
    managed = managed_settings_path()
    return [Path.home() / ".env", paths.root / ".env", paths.fleet_config_dir / ".env", folder / ".env", folder / "bot.conf",
            folder / ".mcp.json", *_settings_files(bot, fleet, paths), *_account_files(bot, fleet, paths),
            *([managed.with_name("managed-mcp.json"), *sorted(managed.with_name("managed-settings.d").glob("*.json"))]
              if managed else []),
            *(paths.fleet_config_dir / one for one in bot.secret_files.values()),
            *([_channel_file(bot)] if telegram_handle(bot) is not None else [])]


def _shell_stops_at(path: Path, name: str) -> int | None:
    """What keeps a shell from the line that sets ``name`` in a level file, or will once it is saved: the number
    of a line above it, 0 when that is not known, and None when the shell gets there.

    ``bash -n``, which runs nothing, is given the file up to that line. What is below it stops no shell before it,
    and what is open above it, such as an ``if`` with no ``fi``, is told only at the end of what is read.
    """
    line = dotenv.key_line(name, "x")
    text = dotenv._with_line(path.read_bytes() if path.exists() else b"", name, line + "\n", path)
    rows = text.split(b"\n")
    upto = rows.index(line.encode()) + 1
    try:
        done = subprocess.run(["bash", "-n"], input=b"\n".join(rows[:upto]) + b"\n", capture_output=True,
                              env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})
    except OSError:
        return None
    if done.returncode == 0 and not done.stderr:
        return None
    said = done.stderr.decode(errors="replace").partition("\n")[0]  # the next one repeats the line itself
    found = re.search(r"(?:at|on) line (\d+)", said) or re.search(r"^bash: line (\d+): ", said)
    return int(found[1]) if found and int(found[1]) < upto else 0


def _stops_at(path: Path, name: str) -> int | None:
    try:
        return _shell_stops_at(path, name)
    except (OSError, CommandFailure):  # a line that sets it in another way, so ``_bot_value`` says what is not known
        return None


class Look:
    """One look at the running bots: what each one's Claude was started with, held in memory only and only while the
    look lasts, since each bot's other keys are in it too. Every bot of this installation, or those of one fleet.

    Each session is asked for its process again at the end (``missed``): a bot that restarted meanwhile was not seen.
    """

    def __init__(self, *scope):
        self.contexts, self._sessions = _sessions(*scope)
        self._first = _processes(self._sessions)
        self.had = {who: process and session_environment.read(process) for who, process in self._first.items()}

    def missed(self) -> dict[tuple[str, str], str | None]:
        """Each bot looked at, by fleet and bot: None when it was seen, else ``STOPPED`` or ``UNSEEN``."""
        now = _processes(self._sessions)
        return {who: None if self.had[who] and now[who] == self._first[who] else
                STOPPED if session == "absent" and not (now[who] or self._first[who]) else UNSEEN
                for who, (session, _process) in self._sessions.items()}


@dataclass
class KeyChange:
    """One key at the fleet's level, or at one bot's: what saving it touches, and then what came of it."""

    context: Any = field(repr=False)
    name: str
    path: Path
    #: The bots that read the key from this level once it is saved.
    bots: tuple[str, ...]
    #: The bots that keep a value of their own for it, each with the place that has it, in words: the bot's
    #: ``.env``, its part of fleet.yaml, or a Claude settings file.
    own: dict[str, str]
    #: The bots an empty line of their own leaves without the key, each with the place that has the line.
    blank: dict[str, str]
    #: The values of ``name`` before this one: what the files gave, and what its bots were seen with before the save.
    old: set[str] = field(repr=False)
    #: The less specific levels whose value this one takes the place of, for this fleet.
    hides: tuple[str, ...]
    #: Whether this level's file had a value.
    replaces: bool
    #: "key", or "value" for what no provider can delete.
    what: str
    #: What the lines of ``own`` give, where that can be told from their text.
    own_values: dict[str, str] = field(default_factory=dict, repr=False)
    #: Which place each bot of ``own`` and ``blank`` has its line in: "bot", `env_tiers.IN_FLEET_YAML` or ``SETTINGS``.
    source: dict[str, str] = field(default_factory=dict)
    #: The Telegram bots whose token this is. With none in its session, a channel reads the one in its own folder.
    channel: frozenset[str] = frozenset()
    #: The names of the keys each bot of this fleet uses, by what it declares.
    reads: dict[str, set[str]] = field(default_factory=dict)
    #: A file whose old value cannot be told from its text, and what it looks like. A bot seen with that settles it.
    unclear: tuple[Path, str | None] | None = field(default=None, repr=False)
    level: str = "fleet"
    #: The bot whose own level it is, or None for the fleet's.
    bot: str | None = None
    #: Those of other teams that get the key from this level's file too (``read_for``).
    also: tuple[Reader, ...] = ()
    #: The plan's session, to ask for this computer's GitHub sign-in with.
    provider: Any = field(default=None, repr=False)
    #: For one bot's level: the files of the less specific ones, which other bots read too.
    shared: tuple[Path, ...] = ()
    #: Whether it is saved before any bot has to use it, as when a service is linked first (``github_link``).
    ahead: bool = False
    #: The file's lines for the name, as they were read. A yes is for these and no others.
    lines: list[str] = field(default_factory=list, repr=False)
    #: Whether the value says, or may say, where a key goes.
    is_address: bool = False
    #: Whether all of it can be shown, since a service that ships with Claudlobby says that it is no secret (``_is_open``).
    is_open: bool = False
    #: The patterns that a new value has to match, each with what the value is (``key_addresses.forms``).
    forms: dict[str, str] = field(default_factory=dict)
    #: The value to save, once there is one (``take``).
    value: str = field(default="", repr=False)
    #: The provider's own words for that, when it is one that a key was found to reach (``KeyChanges.choices``).
    chosen: str = ""
    #: What the last ``look`` saw, by fleet and bot: every bot of this installation, other teams' too.
    seen: dict[tuple[str, str], Seen] = field(default_factory=dict)
    #: This fleet's bots that a look saw with an old key in their session, whatever they declare.
    had_it: set[str] = field(default_factory=set)
    #: The bots with a stop on record, which run on until it is carried out or taken back.
    stopping: frozenset[str] = frozenset()
    #: The bots that somebody asked to be left alone for now, each with that note.
    alone: dict[str, leave_alone.Note] = field(default_factory=dict)
    #: Where it found an old key as text, each file with the number of the line, and the files it could not read.
    written: list[tuple[Path, int]] = field(default_factory=list)
    unreadable: list[Path] = field(default_factory=list)
    #: The files besides those that a file of the bots or fleet.yaml names, and that have an old key too, each with what does.
    named: dict[Path, set[Path | str]] = field(default_factory=dict)
    #: The start files and parts of fleet.yaml that lead to the path of an old key's file.
    leads: set[Path | str] = field(default_factory=set)
    #: The files that an old key is in, or that name one, by path. The key's own old files are together, under "".
    holding: dict[str, KeyFiles] = field(default_factory=dict, repr=False)
    #: The files that it found named in those of the bots, in fleet.yaml or in a running bot's variables, and looked in too.
    looked_in: list[Path] = field(default_factory=list)
    #: Whether this computer's GitHub sign-in is an old key.
    signed_in: bool = False
    #: What it could not look in, as one phrase each.
    skipped: list[str] = field(default_factory=list)
    check: FleetCheck | None = field(default=None, repr=False)
    #: Why the test could not run, when it could not.
    untested: str | None = None
    #: When the value was saved here.
    changed_at: float | None = None
    #: The file had the value already, so nothing is saved.
    kept: bool = False
    #: The bots a restart was asked for, each with why it is not known to be back, or None.
    restarted: dict[str, str | None] = field(default_factory=dict)
    #: What was not recorded or told after the save, each as one sentence.
    gaps: list[str] = field(default_factory=list)

    @property
    def fleet(self) -> str:
        return self.context.fleet.name

    @property
    def users(self) -> list[str]:
        """Every bot that needs the key, wherever it reads it."""
        return sorted((*self.bots, *self.own, *self.blank))

    def _holds(self, value: str) -> bool:
        """The file holds exactly the line that would be written."""
        try:
            return dotenv.written(self.path).get(self.name) == dotenv.key_line(self.name, value)
        except (OSError, UnicodeDecodeError):
            return False

    def take(self, value: str) -> None:
        """Make ``value`` the one to save. When the file has it already, there is nothing to save or record for this one
        (``kept``), and the keys before it are what the bots are seen with."""
        self.value, self.kept = value, self._holds(value)

    def why_again(self, value: str) -> str | None:
        """Why ``value`` cannot be the one to save, as ``why_again`` says it, or since its service takes none like it."""
        return why_again(self.name, value) or next((
            f"does not look like {self.name}, which is: {what}" for pattern, what in self.forms.items()
            if value and not re.fullmatch(pattern, value)), None)

    def changed(self, declared: dict) -> dict:
        """``declared``, as `declared_and_resolved` gives it, once this change is made."""
        then = dict(declared)
        for bot in self.bots:
            needs, values = declared[bot]
            then[bot] = needs, copy.copy(values)
            then[bot][1][self.name] = env_tiers.Resolution(self.name, self.tried, self.level, None)
        return then

    def same_lines(self, done: str) -> None:
        """Refuse, right before the write, a file with other lines for the name by now."""
        if dotenv.lines_for(self.path, self.name) != self.lines:
            self.kept = False
            raise CommandFailure("conflict", f"conflict: what {self.path} has for {self.name} changed after you were asked; "
                                             f"nothing was {done}", hint="run the command again")

    @property
    def is_key(self) -> bool:
        return self.what == "key"

    @property
    def given(self) -> set[str]:
        """What the bots have instead of an old value once they start again."""
        return {self.value}

    def due(self, bot: str | None) -> str:
        """The one of ``given`` that ``bot`` gets, of this fleet, or None for another's."""
        return self.value

    @property
    def others(self) -> set[str]:
        """The old values that are none of those."""
        return self.old - self.given

    @property
    def sought(self) -> set[str]:
        """What an old key is as text, to look for it with."""
        return self.others

    #: The files that an old key is in as its own: a key that is a value is in none.
    files = KeyFiles()

    @property
    def tells_new(self) -> set[str]:
        """What the new key is as text, to tell it from an old one with."""
        return self.given

    def _is_old(self, text: str, bot: str) -> bool:
        return _has_one(self.sought, text, self.is_key) or any(
            one.named_by(text, self.context.paths.bot_runtime(bot)) for one in self.holding.values())

    @property
    def tried(self) -> str:
        """What stands for the new value in its test, before it is saved."""
        return self.value

    def read_back(self) -> None:
        """See, after its test, whether that was about what is saved then. It was, for a value that was typed."""

    def put(self) -> None:
        """Save what the new value names, and say in it where that is. A value that is the key itself names nothing."""

    def take_back(self) -> None:
        """Take that away again, when the new value was not saved."""

    def tell_from_old(self, made: KeyFiles) -> None:
        """Take none of ``made``, which were written just now, for an old file. A key that is a value is in none."""

    @property
    def another(self) -> str:
        """How to call what a bot runs with that is neither the new one nor an old one."""
        return f"another {self.what}"

    #: The folder that a copy of the new file goes in, the bots that could not open it there with all they run, the old files
    #: that are still there, since none is deleted, and whether the new one is among those. A key that is a value has none.
    copies_to, shut_out, old_files, is_read = None, (), (), False

    @property
    def shown(self) -> str:
        """What the person who typed the new value is shown of it: the end of a key, and all of what is none, so that they see
        what they are to say yes to. What was chosen is the provider's own answer, and no key."""
        return (f"{self.value}: {self.chosen}" if self.chosen else shown_address(self.value) if self.is_address else
                self.value if self.is_open else shown_ending(self.value))

    @property
    def already(self) -> str:
        """That the bots had the new value before, in words."""
        return "had this value"

    @property
    def keep(self) -> list[str] | None:
        """Why the key before this one has to stay valid at its provider, as one phrase each, as of the last look.
        Empty when nothing here needs it, and None when no other key was there."""
        unclear = None if self.kept or self.unclear is None or self.unclear[1] in self.old else self.unclear[0]
        if not self.is_key or not (self.others or unclear or self.old and not self.kept):
            return None
        if not unclear and (not self.others or any(
                _has_one((one,), new, True) or _has_one((new,), one, True) for one in self.sought for new in self.given)):
            return [f"{self.this} looks like the same key"]
        why = [*self._held(), *self._written()]
        ours, theirs = _all_private(self.tells_new), _all_private(self.sought)
        if ours and theirs and not all(map(_is_told, ours | theirs)):
            why.append(f"whether {self.this} is the same key cannot be told, since openssl cannot open one of the two, as with a "
                       "passphrase: compare what `openssl pkey -in FILE -pubout` or `ssh-keygen -y -f FILE` prints for each")
        if unclear and unclear not in self.unreadable:
            why.append(f"what it was cannot be told from {unclear}")
        return [*why, *self.unproven]

    def _held(self) -> list[str]:
        """Who has an old key, or may have it: each bot of this installation, whatever it declares, since any program of
        its session can use what is in there."""
        why = []
        for (team, bot), one in sorted({**{(self.fleet, bot): Seen(UNSEEN) for bot in self.reads}, **self.seen}.items()):
            ours = team == self.fleet
            who = bot if ours else f"{bot} of {team}"
            if one.old_in:
                names = "" if ours and one.old_in == (self.name,) else f", as {' and '.join(one.old_in)}"
                names += f", from {' and '.join(one.files)}" * bool(one.files)
                why.append((self._runs_with_it(bot) if ours else f"{who} runs with it") + names + (
                    self.unused(bot) if ours else "") + (
                    f", until it restarts: {restart_command(team, bot)}" if not ours else
                    "" if self.late(bot) and not self.is_back(bot) else
                    ", and a file named below may give it that at each start: change that one first, then restart it: "
                    + self.restart_command(bot) if self._gives_again(bot) else
                    ", also after its restart: what gives it that was not found, so look for it and change that first"
                    if self.is_back(bot) else f", until it restarts: {self.restart_command(bot)}"))
            elif one.has == UNSEEN:
                why.append(f"what {who} runs with could not be seen, so restart it: {restart_command(team, bot)}")
            elif one.has == STOPPED and (ours and bot in self.users or any(reader.at == (team, bot) for reader in self.also)):
                why.append(f"{who} is not running, so what it gets has not been seen: `claudlobby --fleet {team} connector keys "
                           "list` says that once it runs")
            elif ours and self._channel_unseen(bot):
                why.append(f"what {who}'s Telegram channel runs with is not in its session, and it read its token when it "
                           f"started, so restart it: {restart_command(team, bot)}")
        why += [f"whether {reader.who} uses it is not known: {reader.why}" for reader in self.also if reader.at is None]
        if not self.seen:
            why.append("whether a bot of another team runs with it is not known: no running bot could be looked at")
        return why + ["this computer's GitHub sign-in is the same token, so sign `gh` in with another one first"] * self.signed_in

    def _runs_with_it(self, bot: str) -> str:
        return f"{bot} runs with it"

    def unused(self, bot: str) -> str:
        """What to add when nothing that ``bot``, one of this fleet's, declares uses the old key that it has."""
        uses = {*self.saw(bot).old_in} & (self.reads.get(bot, set()) | _SIGN_INS)
        return "" if uses else ", though it declares no use of it"

    def _gives_again(self, bot: str) -> bool:
        """Whether a file that ``bot`` starts from still has an old key, or names one that has, or its part of fleet.yaml does,
        so that a restart may take none out. Until the change is made, the file that it is for is no such one."""
        has = {path for path, _at in self.written if self.changed_at or self.kept or path != self.path}.union(
            *self.named.values(), self.leads)
        return bool(has) and not has.isdisjoint([*_files_of(self.context, bot), _env_of(self.context, bot)])

    def _channel_unseen(self, bot: str) -> bool:
        """Whether its Telegram channel runs with the token that its folder had when it started, whatever is there now."""
        return bot in self.channel and self.saw(bot).has == NONE and not self.is_back(bot)

    def _written(self) -> list[str]:
        """Which files would give an old key to a bot, or may."""
        why = []
        for path in dict.fromkeys(path for path, _at in self.written):
            at = [str(at) for one, at in self.written if one == path]
            why.append(f"{path} has it, in {'line' if len(at) == 1 else 'lines'} {', '.join(at)}, "
                       + self._first(path, "replace or delete it"))
        return [*why, *(f"{path} has it too, and a file that the bots start from names that one, so give it another one first"
                        for path in self.named),
                *(f"{path} could not be read, and may have it" for path in self.unreadable)]

    def _first(self, path: Path, do: str) -> str:
        """What to do with a start file before an old key can go."""
        return ("and other bots read it there, so give them another one first" if path in self.shared else
                f"so {do} first in the fleet's own files, which that one is made from" if path.name in ("bot.conf", ".mcp.json")
                else f"so {do} there first, and restart the bots that start from it" if path.name in _CLAUDES else
                f"so {do} there first")

    #: What the bots have instead of an old key, as `keep` calls it, and the other keys that some have in its place.
    this = "this one"
    in_its_place = ()

    @property
    def unproven(self) -> list[str]:
        """Why that itself leaves an old key wanted, as `keep` says it."""
        missing = [bot for bot in self.bots if self.saw(bot).has in (NONE, ANOTHER) and self.late(bot)
                   and self.reads_from(bot) != "no_key" and not self._channel_unseen(bot)]
        return [f"{self.this} is not known to work"] * (not self.works) + [
            f"{bot} has not been seen with {self.this}" for bot in missing]

    def gives(self, bot: str) -> str:
        """What ``bot`` gets when it starts, in words. One of ``bots``, or one that was seen with that already."""
        return f"the new {self.what}"

    def without(self, bot: str) -> str:
        """That ``bot`` runs with no value for the name, in words."""
        return f"runs without {self.name}"

    def reads_from(self, bot: str) -> str:
        """Where it gets that from: a level, or "no_key"."""
        return self.level

    @property
    def holders(self) -> list[str]:
        """The other bots of this fleet that have an old key in their session, which a restart takes out."""
        return [bot for bot in sorted(self.reads) if bot not in self.users and self.late(bot)]

    @property
    def besides(self) -> list[str]:
        """Those, and the ones that had an old key until a restart was asked for: the bots to say something of besides ``users``.
        A bot can be restarted for another of the keys that change, which says nothing of this one."""
        return sorted({*self.holders, *(self.had_it & {*self.restarted} if self.is_key else ())} - {*self.users})

    @property
    def answers(self) -> list[key_problems.Group]:
        """What the providers said of the tests that this key is part of, for the bots that read it from here."""
        return key_problems.group_results(self.check.results) if self.check else []

    def read_again(self) -> None:
        """Read again what else can have changed since the change was begun. For a new value that is nothing."""

    def _see(self, look: Look, stopping: frozenset[str], alone: dict[str, leave_alone.Note]) -> None:
        """Take from ``look`` what each running bot has, and see where an old key is still written (``KeyChanges.look``)."""
        seen, self.stopping, self.alone = {}, stopping, alone
        _names_in.cache_clear()
        if self.changed_at is None:
            # A bot with a value of its own, or that may have one, says nothing of the one that is saved here.
            self.old |= {(look.had.get((self.fleet, bot)) or {}).get(self.name, "") for bot in (*self.bots, *self.blank)
                         if not self._own_unseen(bot)} - {""}
        old, contexts = self.sought, look.contexts or (self.context,)
        folders = {(team.fleet.name, bot): team.paths.bot_runtime(bot) for team in contexts for bot in team.fleet.bots}
        files, self.holding = start_files(contexts), {}
        self.written, self.unreadable, closed = written_in(files, old, self.is_key, new=self.tells_new)
        if self.is_key:
            self._look_beyond(files, [(_env_of(team, name), bot.env, team.paths.bot_runtime(name))
                                      for team in contexts for name, bot in team.fleet.bots.items()],
                              [(f"{bot} of {team}", had, folders.get((team, bot))) for (team, bot), had in look.had.items() if had],
                              old)
            self.skipped += self._closed(closed)
        for who, missed in look.missed().items():
            bot = who[1] if who[0] == self.fleet else None
            one = Seen(missed) if missed else what_it_has(look.had[who], self.name, self.due(bot), old, self.is_key,
                                                          self.own_values.get(bot), self.holding, folders.get(who))
            if not missed and self.source.get(bot) == SETTINGS and one.has != OLD:
                # Claude puts that file's value over the session's, which so does not show what a connector gets.
                one = Seen(OWN if bot in self.own else NONE, one.old_in)
            seen[who] = one
        self.seen = seen
        self.had_it |= {bot for (team, bot), one in seen.items() if team == self.fleet and one.old_in}
        if self.is_key and any(map(_TELEGRAMS.fullmatch, old)):
            for team in contexts:
                for bot in team.fleet.bots:
                    who, ours = (team.fleet.name, bot), team.fleet.name == self.fleet
                    if telegram_handle(team.fleet.bots[bot]) is not None and who in seen and (
                            seen[who].has not in (UNSEEN, STOPPED)) and not look.had[who].get(TELEGRAM_PLUGIN_TOKEN_VAR) and not (
                            ours and (bot in self.channel or self.is_back(bot))):
                        self.skipped.append(f"what the Telegram channel of {bot if ours else f'{bot} of {who[0]}'} read in its own "
                                            "folder when it started")

    def _own_unseen(self, bot: str) -> bool:
        """Whether a line in the ``.env`` of ``bot`` may set the name in a form that only a shell reads, for a change of
        another file."""
        path = self.context.paths.bot_runtime(bot) / ".env"
        try:
            return path != self.path and any(_may_set(line, self.name) for line in _text(path).split("\n"))
        except OSError:
            return False

    def saw_nothing(self) -> None:
        self.seen, self.written, self.unreadable, self.named, self.leads = {}, [], [], {}, set()
        self.looked_in, self.skipped, self.signed_in, self.holding = [], [], False, {}

    @staticmethod
    def _closed(places) -> list[str]:
        return [f"what may be a private key in {place}, since it has a passphrase or a form that does not tell" for place in places]

    def _look_beyond(self, files, given, sessions, old) -> dict[Path, set[Path | str]]:
        """See whether an old key is in a file that the start files, ``given`` or ``sessions`` name (``named_in``), or signs this
        computer in to GitHub. Only that is said of either, and what could not be looked in. Gives back every such file, with
        those that name it."""
        named, self.skipped = named_in(files, given, sessions)
        if (program := self.context.paths.package.installation) is not None:  # whose own files are no place for a key
            named = {path: by for path, by in named.items() if not path.is_relative_to(program.directory)}
        found, unreadable, closed = written_in(named, old, True, _A_NAMED_FILE, self.tells_new)
        self.looked_in = [path for path in named if path not in unreadable]
        self.named = {path: named[path] for path, _at in found if named[path]}
        self.holding = {str(path): KeyFiles.at(path) for path, _at in found}
        self.skipped += [f"{path}, which is too large or could not be read" for path in unreadable if not _holds_no_key(path)]
        new = _all_private(self.tells_new)
        self.skipped += self._closed([*closed, *(
            f"the {name} that {who} runs with" for who, had, _folder in sessions for name, text in had.items()
            if _all_private(old) and not all(map(_is_told, _private_keys(text).keys() - new)) and not _has_one(old, text, True))])
        if any(len(_bare(one)) < _FINDABLE for one in old):
            self.skipped.append("a longer text with it inside, since it is too short to tell that from chance")
        self.signed_in = False
        if self.provider is not None and self.provider.gh and any(_GITHUBS.fullmatch(one) for one in old):
            token = _gh_token(self.provider)
            self.signed_in = token in old if isinstance(token, str) else False
            if isinstance(token, Answer) and token.result != "missing":
                self.skipped.append("this computer's GitHub sign-in, which could not be read")
        return named

    def saw(self, bot: str) -> Seen:
        """What the last look saw of ``bot``, one of this fleet's."""
        return self.seen.get((self.fleet, bot), Seen(UNSEEN))

    def late(self, bot: str) -> bool:
        """Whether a restart gives ``bot`` something it was not seen with, as far as that can be told."""
        has = self.saw(bot).has
        if bot not in self.users:
            return self.is_key and bool(self.saw(bot).old_in) and not self._gives_again(bot)
        if bot in self.own:
            own = self.own_values.get(bot)
            return has == NONE or has in (OLD, ANOTHER) and own is not None and not self._is_old(own, bot)
        return has in (OLD, ANOTHER) or bot in self.bots and has in (NONE, UNSEEN)

    @property
    def works(self) -> bool:
        """The provider took the new value, for every bot that reads it from here."""
        groups = key_problems.group_results(self._answered()) if self.check else []
        return bool(groups) and all(group.state == "works" for group in groups)

    def _answered(self) -> list:
        """The results of ``check`` that are about what the bots have instead of an old key."""
        return list(self.check.results)

    def standing(self) -> list[dict]:
        """How each bot that needs the key stands after the last look, as the doors give it on."""
        return [{"bot": bot, "reads": "own_value" if bot in self.own else "no_key" if bot in self.blank else self.reads_from(bot),
                 "runs_with": self.saw(bot).has,
                 "may_use_the_old_one": self.saw(bot).has == UNSEEN or bool(self.saw(bot).old_in),
                 "stopping": bot in self.stopping, "restarted": self.is_back(bot), "problem": self.restarted.get(bot)}
                for bot in self.users]

    def record(self, answers: tuple, by: str) -> None:
        """Record the change, which a person made ``by`` that door, and ``answers``, what the tests said that is told with
        this one. Never raises: the file is changed whatever happens here, and what did not is in ``gaps``."""
        self._record(self.action, by)
        if answers:
            self._report(replace(self.check, results=answers))

    #: What was done, as its record has it.
    action = "set"

    def _record(self, action: str, by: str) -> None:
        """The ``key_changed`` event: which key, where, what and through what. Never the value, its
        length, its last characters or a hash of it."""
        from .plane.emit_api import emit_batch
        from .plane.fleet_events import fleet_event_request

        at = datetime.fromtimestamp(self.changed_at, timezone.utc).isoformat()
        try:
            raw = fleet_event_request(
                "key_changed", fleet=self.fleet, subject_kind="fleet", subject=self.fleet, source=SOURCE,
                occurred_at=at, data={"key": self.name, "level": self.level, **({"bot": self.bot} if self.bot else {}),
                                      "action": action, "by": by})
            status = emit_batch(self.context.paths.root, [raw])[0].status
        except Exception as exc:  # noqa: BLE001 - the file is changed whatever the Plane does
            self.gaps.append(f"The change itself was not recorded ({type(exc).__name__}).")
        else:
            if status == "spooled":
                self.gaps.append("The change is not recorded yet: its record waits until the Plane can take it.")

    def _report(self, check: FleetCheck) -> None:
        """Record the test's answer. That ends the key's open problem and tells its bots."""
        def deliver(context, bot: str, text: str) -> str:
            return key_problems._deliver(context, bot, text + (
                self.told_when_it_works if self.works and self.due(bot) else ""))

        again = f"Once the Plane is back, `claudlobby --fleet {self.fleet} host credentials check` records it."
        try:
            report = key_problems.report(self.context, check, notify=quiet_notify, deliver=deliver, saved=False)
        except Exception as exc:  # noqa: BLE001 - as above
            self.gaps.append(f"The test's answer was not recorded ({type(exc).__name__}). {again}")
            return
        if why := report.record_unusable or report.unrecorded:
            self.gaps.append(f"The test's answer was not recorded: {why}. {again}")
        if missed := unreached(report.sent, self.context.fleet.manager):
            self.gaps.append(f"The message about this key did not reach {', '.join(missed)}.")

    #: What a bot that is told that the key works gets to know besides, since it may run with the one before.
    told_when_it_works = " If your session began before the key was saved, it gets the new one when it next starts."

    def is_back(self, bot: str) -> bool:
        return self.restarted.get(bot, "never asked for") is None

    def restart_command(self, bot: str) -> str:
        return restart_command(self.fleet, bot)


class OldFile(NamedTuple):
    """One file that the bots had for a key, as it was when it was first looked at."""

    files: KeyFiles
    #: The keys in it that the new file does not have, as texts to look for, or None when it could not be read.
    keys: frozenset[str] | None


def _is_a_path(value: str) -> bool:
    """Whether ``value`` can be shown as a file's path: its folder is there. Else it may be a key, typed where the path goes."""
    folder = os.path.dirname(value)
    return folder.startswith("/") and folder.strip("/") != "" and os.path.isdir(folder)


@dataclass
class KeyFileChange(KeyChange):
    """A key that is a file: the bots get its path. An old key is in an old file, which is the one that the bots had until now
    and each older copy of this level. It is looked for by that file, wherever it is named, and by the keys in it. A bot that
    has the file may have the key in memory, whatever is in there by now, and only a restart ends that.

    Until there is a new file to read this is a value like any other, since a ``_PATH`` can be a folder's too."""

    #: The file that the bots had until now, where that can be told.
    now: str | None = field(default=None, repr=False)
    #: The new file, and what is in it as text.
    file: Path | None = None
    text: str = field(default="", repr=False)
    #: The same as it is, when a copy of that file is what the bots get.
    copied: bytes | None = field(default=None, repr=False)
    #: Each old file, by the path that the bots had.
    had: dict[str, OldFile] = field(default_factory=dict, repr=False)
    #: Whether the folder with the copies could not be looked in, so that older ones are not known.
    closed: bool = False
    #: Each place that still names an old file, and what to do there.
    naming: list[str] = field(default_factory=list)

    def take(self, value: str) -> None:
        super().take(value)
        if os.path.isdir(value) and not any(map(os.path.isfile, self.old)):
            return
        content = b""
        with suppress(OSError, ValueError):
            content = read_file(Path(value))
        self._is_in(Path(value), content)

    def take_copy(self, file: Path | None, content: bytes) -> None:
        """Make a copy of ``file``, which has ``content`` in it, the one to save. When the bots get such a copy already,
        there is nothing to save. A key that came in no file has None, and can be tested only once it is saved."""
        self._is_in(file, content)
        self.copied, self.value, self.kept = content, "", False
        here = _plain_path(self.lines[-1]) if self.lines else None
        with suppress(OSError, ValueError):
            if here and Path(here).is_relative_to(self.folder) and read_file(Path(here)) == content:
                super().take(here)

    def _is_in(self, file: Path | None, content: bytes) -> None:
        self.file, self.text, self.what = file, content.decode(errors="replace").strip(), "key"
        self.had.clear()
        try:
            self.old |= {str(one) for one in self.folder.iterdir() if one.name.startswith(
                (f"{self.name}.", dotenv.key_file_copy(self.name)))}
        except OSError as exc:
            self.closed = not isinstance(exc, FileNotFoundError)

    def _was_in(self, path: str) -> OldFile:
        if path not in self.had:
            was = ""
            with suppress(OSError, ValueError):
                was = read_file(Path(path)).decode(errors="replace").strip()
            self.had[path] = OldFile(KeyFiles.at(path), self._not_in_the_new(was) if was else None)
        return self.had[path]

    def _not_in_the_new(self, was: str) -> frozenset[str]:
        """The keys in ``was``, the text of an old file, that the new one does not have: its private keys, or, when it has none,
        all of it."""
        new = _private_keys(self.text)
        if theirs := _private_keys(was):
            return frozenset(key for one, (_line, key) in theirs.items() if one not in new)
        same = self.text and (was in self.text or self.text in was) or (
            isinstance(settings := _json(was), (dict, list)) and settings == _json(self.text))
        return frozenset() if same else frozenset({was})

    def saw_nothing(self) -> None:
        super().saw_nothing()
        self.naming = []

    @property
    def folder(self) -> Path:
        """Where the copies of this level's files are."""
        return self.context.paths.root.joinpath(dotenv.KEY_FILES, *filter(None, (self.fleet, self.bot)))

    @property
    def copies_to(self) -> Path | None:
        return self.folder if self.copied is not None and not self.kept else None

    @property
    def tried(self) -> str:
        return str(self.file) if self.copied is not None else self.value

    def read_back(self) -> None:
        if self.copied is None:
            return
        with suppress(OSError):
            if read_file(self.file) == self.copied:
                return
        self.check, self.untested = None, "the file changed while it was tested, and what it had before is what is saved"

    def put(self) -> None:
        if self.copied is not None:
            self.value = str(dotenv.set_key_file(self.context.paths.root, self.fleet, self.name, self.copied, bot=self.bot))

    def take_back(self) -> None:
        if self.copied is not None and self.value and not self._holds(self.value):
            Path(self.value).unlink(missing_ok=True)

    def tell_from_old(self, made: KeyFiles) -> None:
        self.had = {path: was._replace(files=was.files.before(made)) for path, was in self.had.items()}

    @property
    def shown(self) -> str:
        return f"the one in {self.file}" if self.text else super().shown

    @property
    def already(self) -> str:
        return "named a file with this key" if self.text else super().already

    @property
    def another(self) -> str:
        return "another file" if self.is_key else super().another

    @property
    def others(self) -> set[str]:
        """The old files, but for those with this same key in them: such a one is another place for it."""
        return {path for path in super().others if not (self.is_key and self._was_in(path).keys == frozenset())}

    @property
    def sought(self) -> set[str]:
        if not self.is_key:
            return super().sought
        return set().union(*(self._was_in(path).keys or () for path in self.others))

    @property
    def tells_new(self) -> set[str]:
        return {self.text} if self.is_key else super().tells_new

    @property
    def files(self) -> KeyFiles:
        return reduce(or_, (self._was_in(path).files for path in self.others), KeyFiles()) if self.is_key else KeyFiles()

    @property
    def old_files(self) -> list[str]:
        return [path for path in sorted(super().others) if _is_a_path(path) and os.path.lexists(path)] if self.is_key else []

    @property
    def is_read(self) -> bool:
        """Whether the new file, as it was given, is itself one that the bots have or had."""
        return os.path.realpath(self.file) in map(os.path.realpath, (self.value, *self.old_files))

    @property
    def keep(self) -> list[str] | None:
        """The same, but never empty for the key that the bots had already: that is not one to delete."""
        keep = super().keep
        if not self.is_key or self.now is None or not (
                self.now in self.given or self._was_in(self.now).keys == frozenset()):
            return keep
        same = [f"{self.this} looks like the same key"] * (not self.kept)
        return list(dict.fromkeys([*same, *(keep or [])])) or None

    def _look_beyond(self, files, given, sessions, old) -> dict[Path, set[Path | str]]:
        named, its = super()._look_beyond(files, given, sessions, old), self.files
        # Of an old file itself it is said for each place that names it.
        self.named = {path: by for path, by in self.named.items() if not its.has(path)}
        self.holding = {path: one for path, one in self.holding.items() if not its.has(Path(path))} | {"": its}
        self.naming, self.leads, not_told = [], set(), "since it has the name of the old file, but not its whole path"
        for path in dict.fromkeys([*files, *self.looked_in]):
            if path == self.path and self.changed_at is None and not self.kept:
                continue  # its line is what changes
            begins = files.get(path) or [None]
            if found := _line_that(lambda text, begins=begins: any(its.named_by(text, one) for one in begins), path):
                if by := named.get(path, {path}):  # else only a running bot's variable names it, and a restart can end that
                    self.leads |= {*by, path}
                    self.naming.append(f"{path} still names {self._called(found[1], begins)}, in line {found[0]}, "
                                       f"{self._first(path, 'change that')}")
                if path in named:
                    self.holding[str(path)] = KeyFiles.at(path)
            elif found := _line_that(lambda text, begins=begins: its.may_be_meant_by(text, begins), path):
                self.skipped.append(f"what line {found[0]} of {path} means, {not_told}")
        for where, variables, folder in given:
            texts = list(map(str, variables.values()))
            if (text := next((one for one in texts if its.named_by(one, folder)), None)) is not None:
                self.leads.add(where)
                self.naming.append(f"{where} still names {self._called(text, [folder])}, so change that first, and run "
                                   f"`{APPLY_SETTINGS}`")
            elif any(its.may_be_meant_by(one, [folder]) for one in texts):
                self.skipped.append(f"what {where} means, {not_told}")
        self.skipped += [f"what {name} of {who} means, {not_told}" for who, had, folder in sessions for name, text in had.items()
                         if its.may_be_meant_by(text, [folder])]
        if not all(map(_is_told, _all_private(old))):
            self.skipped.append("a copy of the old key in another form, since openssl cannot open the old one")
        if any(re.search(r"[\s{:=]", one) and not _sought(one).private for one in old):
            self.skipped.append("a text with only a part of the old file in it, since which part of it is the key cannot be told")
        return named

    def _called(self, text: str, begins) -> str:
        """The old file that ``text`` names, from one of the folders ``begins`` on, as it can be shown."""
        path = next(path for path in sorted(self.others) if any(self._was_in(path).files.named_by(text, one) for one in begins))
        return f"the old file, {path}" if _is_a_path(path) else "the old value, which is not shown since it may be a key"

    def _runs_with_it(self, bot: str) -> str:
        since = bot in self.bots and self.late(bot) and not self.is_back(bot)
        return f"{bot} was started before the new file was saved, and runs with the old one" if since else (
            super()._runs_with_it(bot))

    def _written(self) -> list[str]:
        why = [*super()._written(), *self.naming]
        for path in sorted(self.others):
            if self._was_in(path).keys is None:
                why.append(f"the old file, {path}, could not be read or has nothing in it, so what its key was cannot be told"
                           if _is_a_path(path) else "a value that the bots had for it leads to no file, so what its key was "
                           "cannot be told. It is not shown, since it may be a key itself")
        return why + [f"{self.folder} could not be looked in, and may have older files of it"] * self.closed

    @property
    def shut_out(self) -> list[str]:
        """The bots whose own shell cannot open a copy that is saved here: their isolation denies the folder, and a sandbox
        holds what a shell starts to that. A connector's program is in no sandbox."""
        bots = self.context.fleet.bots
        return [bot for bot in self.bots if self.copied is not None and bots[bot].isolation.shared_config
                and bots[bot].sandbox.enabled]


class KeyChanges:
    """The keys that change at one level on one yes, each a ``KeyChange``. New values are tested together, as the bots will
    have them. One look says what the bots have, one write puts all in the file, and a bot restarts once for all of them."""

    def __init__(self, keys: list[KeyChange], reading: Reading | None = None):
        first, self.keys = keys[0], keys
        self.context, self.fleet, self.bot, self.level, self.path = first.context, first.fleet, first.bot, first.level, first.path
        #: The names that stay as they are, each with why.
        self.left: dict[str, str] = {}
        #: The saved keys that go to another address with these changes, as of the last test.
        self.elsewhere: list[key_addresses.Elsewhere] = []
        #: That test, and what of it waits for the person's yes, by bot and key (``test_there``).
        self._whole: FleetPlan | None = None
        self._waiting: set[tuple[str, str]] = set()
        self.restarted = first.restarted
        self._reading = reading
        for one in keys:
            one.restarted = self.restarted

    def drop(self, change: KeyChange, why: str = "no value was given") -> None:
        """Leave the key of ``change`` as it is, whether it is one of these or was offered besides."""
        self.keys = [one for one in self.keys if one is not change]
        self.left[change.name] = why

    def add(self, change: KeyChange, value: str, chosen: str = "") -> None:
        """Save ``value`` too, for a change from ``lacks`` or ``choices``."""
        change.restarted, change.chosen = self.restarted, chosen
        change.take(value)
        self.keys.append(change)

    @property
    def kept(self) -> bool:
        """The file had every value already, so nothing is saved."""
        return all(one.kept for one in self.keys)

    @property
    def is_done(self) -> bool:
        """Something was changed: the file, or what a bot runs with."""
        return bool(self.restarted) or any(one.changed_at for one in self.keys)

    def before(self, bot: str, name: str) -> str | None:
        """What ``bot`` got for ``name`` before these changes."""
        return getattr(self._reading.declared[bot][1].get(name), "value", None) or None

    def _then(self) -> dict:
        """What each bot of the fleet declares and gets once these changes are made."""
        return reduce(lambda declared, one: one.changed(declared), self.keys, self._reading.declared)

    def _plan(self):
        """The test of every key of the fleet, with the new values for the bots that get them."""
        return plan_fleet(self.context.paths, self.context.fleet, declared=self._then())

    def lacks(self) -> list[tuple[KeyChange, str]]:
        """The other values that a test of these keys needs and that a bot has nowhere, each as a change to take a value for,
        with the key that it is needed for. One that cannot be saved here is left out, and the test then names it."""
        found = {}
        with suppress(Exception):  # the test says what is wrong
            plan = self._plan()
            for one in self.keys:
                for target in plan.only(one.name, one.bots).targets:
                    if target.answer is not None and target.answer.at_fault:
                        found.setdefault(target.answer.at_fault, (target.key, set()))[1].add(target.bot)
        return [(change, key) for name, (key, bots) in found.items() if (change := self._also(name, bots))]

    def _also(self, name: str, bots: set[str]) -> KeyChange | None:
        """What saving ``name`` too would touch, when one of ``bots``, which have no value for it, would get it."""
        if name in (*(one.name for one in self.keys), *self.left):
            return None
        try:
            change = _set_change(self._reading, name)
        except (CommandFailure, OSError):
            return None
        return change if bots & {*change.bots} else None

    def moves(self) -> list[key_addresses.Elsewhere]:
        """The saved keys that go to another address with these changes. Nothing is sent to tell that. A key whose new value
        is one of these is none of them."""
        def typed(bot: str, name: str) -> bool:
            return any(one.name == name and one.tried and bot in one.bots for one in self.keys)

        self.elsewhere = key_addresses.elsewhere(self.context.paths, self._reading.declared, self._then(), typed)
        return self.elsewhere

    def test(self, plan: Callable | None = None, asking: Callable = lambda: None) -> None:
        """Ask the providers about the keys as the bots would have them, before anything is saved: about the new values, or
        about what ``plan`` returns. A request that says something of several keys is sent once.

        A key that was saved before, and that no bot sends to this address yet, is not sent there either: ``elsewhere`` has
        it, for the person to say yes to first. ``asking`` is called once something is about to be sent. A provider that
        refuses a key, or gives no answer, is an answer here. A test that breaks leaves ``untested``."""
        new = {(one.bot, one.key) for one in self.moves() if one.new}

        def without_those() -> FleetPlan:
            self._whole = (plan or self._plan)()
            self._waiting = {(one.bot, one.key) for one in self._whole.targets if one.pending and any(
                (one.bot, name) in new for name in (one.key, *one.reads))}
            return replace(self._whole, targets=[replace(one, answer=_WAITS, checked=False) if (one.bot, one.key) in self._waiting
                                                 else one for one in self._whole.targets])

        self._waiting = set()
        for one in self.keys:
            one.check = None
        self._ask(without_those, self.keys, asking)
        self.look()

    @property
    def waits(self) -> bool:
        """Whether the test of a saved key at another address waits for the person's yes."""
        return bool(self._waiting)

    def test_there(self) -> list[KeyChange]:
        """Ask what waited for the person's yes, now that they gave it. The changes that this says something of."""
        about = [one for one in self.keys if any(
            (target.bot, target.key) in self._waiting for target in self._whole.only(one.name, one.bots).targets)]
        self._ask(lambda: self._whole, about)
        if not any(one.untested for one in about):
            self._waiting = set()
        return about

    def _ask(self, plan: Callable[[], FleetPlan], about: list[KeyChange], asking: Callable = lambda: None) -> None:
        try:
            whole = plan()
            plans = [whole.only(one.name, one.bots) for one in self.keys]
            targets = [target for its in plans for target in its.targets]
            if any(target.pending for target in targets):
                asking()
            ask(targets)
            for one, its in zip(self.keys, plans):
                one.check, one.untested = its.run(), None
                one.read_back()
        except Exception as exc:  # noqa: BLE001 - a test that breaks never stops the change
            for one in about:
                one.untested = f"the test could not run ({type(exc).__name__})"

    def choices(self) -> list[Choice]:
        """What the last test found that a key reaches, where that settles a value that its bots have nowhere: what is so
        whichever one is chosen, as a choice with one option, and what depends on it. A value that would reach a bot that it
        was not found for, or that may be set already, is not offered, and ``left`` says why."""
        found = []
        for one in self.keys:
            reaches = {result.bot: result.choices for result in (one.check.results if one.check else ())
                       if result.key == one.name and result.bot in one.bots}
            lacking = {bot: [name for name in sorted({name for choice in choices for name in choice["settles"]})
                             if unset(self._reading.declared[bot][1].get(name))] for bot, choices in reaches.items()}
            taken: set[str] = set()
            # A value is one of those found for a bot that has none, and first for the one that lacks most, so that they fit.
            for bot in sorted(reaches, key=lambda bot: -len(lacking[bot])):
                choices = reaches[bot]
                changes = {name: change for name in lacking[bot] if name not in taken and (
                    change := self._offer(one, name, bot, reaches))}
                taken |= {*changes}
                the_same = {name for name in changes if len({choice["settles"].get(name) for choice in choices}) == 1}
                for names in (the_same, {*changes} - the_same):
                    options: dict[tuple, list[dict]] = {}  # by what each settles
                    for choice in choices:
                        values = {name: value for name, value in choice["settles"].items() if name in names}
                        if values:
                            options.setdefault(tuple(sorted(values.items())), []).append(choice)
                    if options:
                        found.append(Choice(one.name, changes,
                                            [(_in_words(alike), dict(values)) for values, alike in options.items()]))
        return found

    def _offer(self, key: KeyChange, name: str, bot: str, reaches: dict[str, tuple]) -> KeyChange | None:
        """The change of ``name``, which ``bot`` has no value for, to one of those that ``key`` was found to reach, or None.
        Every bot that would get the value has to have none, to get the key too, and to have been found to reach the same."""
        if name in self.left:
            return None
        change = self._also(name, {bot})
        for each in dict.fromkeys((bot, *(change.bots if change else ()))):
            if unseen := _set_unseen(self._reading.plan.session, self._reading.declared[each][1], name, _may_set_at_all):
                self.left[name] = unseen.detail
                return None
        if change is None:
            return None

        def settles(bot: str) -> set:
            return {choice["settles"].get(name) for choice in reaches.get(bot, ())}

        with_it = {*key.bots, *(reader.who for reader in key.also if reader.at)}
        for who, why in (
                ([each for each in (*change.bots, *(reader.who for reader in change.also if reader.at)) if each not in with_it],
                 f"goes to {{}} too, and this {key.name} does not"),
                ([each for each in change.bots if settles(each) != settles(bot)],
                 "goes to {} too, and the test did not find the same there"),
                ([reader.who for reader in change.also if not reader.at],
                 "may go to {} too, which cannot be told")):
            if who:
                every = " and ".join(part for part in (", ".join(who[:-1]), who[-1]) if part)
                self.left[name] = (f"a value in {self.path} {why.format(every)}. For {bot} alone: "
                                   f"`claudlobby --fleet {self.fleet} connector keys set {key.name} --bot {bot}`")
                return None
        return change

    def look(self) -> None:
        """See what each running bot of this installation has, which of this fleet's are being stopped or are to be
        left alone, and where an old key is still written. For the door to ask again each time it uses them: a bot can
        start, stop, restart, or have its stop taken back meanwhile.

        The stops come first. One leaves the record only after its session is gone, so a stop that ends
        between the two is seen as a bot that is not running, never as one that runs on.
        """
        paths = self.context.paths
        for one in self.keys:
            one.read_again()
        bots = {bot: paths.bot_runtime(bot) for one in self.keys for bot in (*one.users, *one.reads)}
        stopping = frozenset(bot for bot, folder in bots.items() if _is_stopping(paths.root, folder))
        alone = {bot: note for bot, folder in bots.items() if (note := leave_alone.standing(folder))}
        look = Look(paths.root)
        for one in self.keys:
            one._see(look, stopping, alone)

    def saw_nothing(self) -> None:
        for one in self.keys:
            one.saw_nothing()

    def save(self) -> None:
        """Save every new value in one step. A failure raises ``CommandFailure``, with the file as it was."""
        new = [one for one in self.keys if not one.kept]

        def the_same() -> None:
            for one in self.keys:
                one.same_lines("saved")

        def put() -> None:
            # A Ctrl-C waits until each file has its place in its change, so that ``take_back`` knows of it.
            before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
            try:
                for one in new:
                    one.put()
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, before)

        try:
            self.write(lambda: (put(), dotenv.set_keys(self.path, {one.name: one.value for one in new}, last_check=the_same)),
                       lambda: all(one._holds(one.value) for one in new), "saved")
        except BaseException:
            for one in new:
                one.take_back()
            raise

    def write(self, write, is_done, done: str) -> None:
        """``write`` the file, which ``is_done`` can tell of afterwards, and say in each change when that was."""
        def now() -> None:
            at = datetime.now(timezone.utc).timestamp()
            made = reduce(or_, map(KeyFiles.at, (self.path, *(one.value for one in self.keys if one.copies_to))))
            for one in self.keys:
                one.changed_at = None if one.kept else at
                one.tell_from_old(made)

        try:
            write()
            now()
        except OSError as exc:
            what = "the key was not" if sum(not one.kept for one in self.keys) == 1 else "none of the keys was"
            raise CommandFailure("unavailable", f"{what} {done} ({exc.strerror or type(exc).__name__}); "
                                                f"{self.path} is as it was") from exc
        except KeyboardInterrupt:
            if not is_done():
                raise
            # It came after the new file was in place: that much is done, so the rest goes on.
            now()

    def record(self, by: str = "terminal") -> None:
        """Record each change, made ``by`` that door, and the answers to the tests (``KeyChange.record``). One test can be
        about several of the keys, and each of them asked for its own bots. A key's problem ends only when all of its bots
        have an answer, so those go together: to the change of the key that they are about, or else to the first that asked."""
        saved = [one for one in self.keys if not one.kept]
        answers, teller = {}, {}
        for one in saved:
            for answer in one.check.results if one.check else ():
                if (answer.bot, answer.part_of or answer.key) in self._waiting:
                    continue
                answers[answer.bot, answer.key] = answer
                teller.setdefault(answer.part_of or answer.key, one)
        teller |= {one.name: one for one in saved}
        for one in saved:
            try:
                one.record(tuple(answer for answer in answers.values() if teller[answer.part_of or answer.key] is one), by)
            except KeyboardInterrupt:
                one.gaps.append("Recording it was interrupted from this terminal, so its record may be missing.")

    @property
    def stopping(self) -> frozenset[str]:
        return frozenset().union(*(one.stopping for one in self.keys))

    @property
    def alone(self) -> dict[str, leave_alone.Note]:
        return reduce(or_, (one.alone for one in self.keys), {})

    def late(self, bot: str) -> bool:
        """Whether a restart gives ``bot`` one of the keys that it was not seen with, as far as that can be told."""
        return any(one.late(bot) for one in self.keys)

    def to_restart(self) -> Restarts:
        """The bots that a change reaches only when they start again, as of the last look."""
        late = [bot for bot in sorted({bot for one in self.keys for bot in (*one.users, *one.holders)}) if self.late(bot)]
        here = [bot for bot in late if bot not in self.stopping]
        return Restarts([bot for bot in here if bot not in self.alone], [bot for bot in here if bot in self.alone],
                        [bot for bot in late if bot in self.stopping],
                        sorted({bot for one in self.keys for bot in one.bots if one.saw(bot).has == STOPPED}))

    def restart(self, bot: str) -> None:
        """Restart ``bot``, and keep in ``restarted`` what came of it. One that was not recorded is told with a key that it
        was for."""
        from .bot_operations import BotLifecycleError, set_bot_running

        self.restarted[bot] = "it was interrupted from this terminal, and may still be under way"
        done = None
        try:
            done = set_bot_running(root=self.context.paths.root, fleet=self.fleet, bot=bot, running=True, restart=True)
        except BotLifecycleError as exc:
            done, self.restarted[bot] = exc, str(exc)
        except Exception as exc:  # noqa: BLE001 - one bot's restart never stops the next, or hides the save
            self.restarted[bot] = f"the restart failed ({type(exc).__name__})"
        else:
            self.restarted[bot] = None
        if done is not None and done.recording == "degraded":
            about = next((one for one in self.keys if one.late(bot)), self.keys[0])
            about.gaps.append(f"The restart of {bot} was not recorded, so the events don't show who asked for it.")


class Restarts(NamedTuple):
    """The bots that a change reaches only when they start again (``KeyChanges.to_restart``)."""

    running: list[str]
    #: Those that somebody asked to be left alone for now, and those with a stop on record.
    alone: list[str]
    stopping: list[str]
    stopped: list[str]


#: What stands for the answer about a saved key that no bot sends to this address yet, until the person says yes.
_WAITS = Answer("unknown", "a saved key is sent to no new address before your yes")


class Choice(NamedTuple):
    """What a key reaches, to choose one of, where that settles other values that its bots have nowhere."""

    key: str
    #: The change of each of those values, by its name.
    changes: dict[str, KeyChange]
    #: Each one in words, with the values that it gives, by name.
    options: list[tuple[str, dict[str, str]]]


def _in_words(choices: list[dict]) -> str:
    """What one of a provider's choices is, or what several have in common, on one line with its name first. The words are the
    provider's, so nothing in them may move a terminal's cursor, or push what stands behind them off the line."""
    def said(value) -> str:
        text = " ".join("".join(one if one.isprintable() else " " for one in str(value)).split())
        return text if len(text) <= _NAME else text[:_NAME] + "..."

    fields = {name: said(value) for name, value in choices[0].items() if name != "settles" and value is not None
              and all(other.get(name) == value for other in choices)}
    named = fields.pop("name", "")
    rest = ", ".join(f"{name} {words}" for name, words in fields.items() if words)
    return f"{named} ({rest})" if named and rest else named or rest


def restart_command(fleet: str, bot: str) -> str:
    return f"claudlobby --fleet {fleet} bot restart {bot}"


def quiet_notify(context, check, event: str, text: str) -> str:
    """``key_problems._notify`` without its lines for a job's log: this is a person's screen."""
    with redirect_stderr(io.StringIO()):
        return key_problems._notify(context, check, event, text)


def unreached(sent, manager: str) -> list[str]:
    """Whom the messages about a key did not reach, by what their carriers said (``key_problems.Report.sent``)."""
    missed = []
    for said in sent:
        who, _, how = said.partition(": ")
        if who not in (*key_problems.EVENTS, key_problems.UNUSABLE):
            missed += [who] if how.startswith(("failed", "not sent")) else []
            continue
        if "manager failed" in how or "not sent" in how:
            missed.append(manager)
        if "telegram failed" in how:  # and not "unconfigured": then there is no chat to reach
            missed.append("the Telegram chat")
    return missed


def _is_stopping(root: Path, bot_dir: Path) -> bool:
    """Whether a stop is on record for the bot, one that cannot be read included: ``bot restart`` refuses both."""
    try:
        return stop_request.on_record(root, bot_dir) is not None
    except OSError:
        return False  # its restart then says why it is refused


def _sessions(root: Path, fleet: str | None = None, seconds: float | None = None) -> tuple[tuple, dict]:
    """The applied teams of this installation, or ``fleet`` alone, and each of their bots' sessions with the call that
    asks for the process in it (``observe_sessions``). Both are empty when that cannot be read. With ``seconds`` the look
    has that time alone, and each of those calls a quarter of it: a session that doesn't answer was not seen."""
    from .directory import published_directory
    from .directory_observations import observe_sessions

    try:
        found = published_directory(root, fleet)
        return found.contexts, observe_sessions(found, monotonic() + (seconds or _LOOK_S), *([seconds / 4] if seconds else []))
    except Exception:  # noqa: BLE001 - a session that cannot be seen is one that may run
        return (), {}


def _processes(sessions: dict) -> dict:
    """The process in each of ``sessions`` now. They are asked at the same time, so one that hangs holds up no other."""
    with ThreadPoolExecutor(len(sessions) or 1) as pool:
        return dict(zip(sessions, pool.map(lambda one: one[1](), sessions.values())))


def _told(found: env_tiers.Resolution) -> str | None:
    """The value of a level's line without a comment behind it, when its form is one that every shell reads alike."""
    return _plainly(dotenv.written(found.path).get(found.name, ""))


def _plainly(line: str) -> str | None:
    """What ``line`` gives its name, or None when shells may read it in more than one way."""
    alike = _ALIKE.fullmatch(line.partition("=")[2])
    return next((one for one in alike.groups() if one is not None), None) if alike else None


def _plain_path(line: str) -> str | None:
    """The same for the path of a key's file, which may begin with the home folder, as in ``_bot_value``."""
    raw = line.partition("=")[2]
    if not (home := _HOME.match(raw)):
        return _plainly(line)
    rest = _plainly(f"={home[1] or ''}{raw[home.end():]}")
    return None if rest is None else str(Path.home() / rest)


def _own_line(context, bot: str, name: str, found, level: str) -> tuple[str, str, str | None] | None:
    """The line of its own that ``bot`` has for ``name`` and that wins over ``level``: which place it is in, that place
    in words, and its value, None when that cannot be told. ``found`` is what the bot resolves it to."""
    line = next(iter(lines_giving(context, bot, name, found)), None)
    if line is None or line.level not in OF_A_BOT or line.level == level:
        return None
    if line.level == SETTINGS:
        return SETTINGS, str(line.file), in_settings(context, bot, name)[1]
    if line.level == "bot":
        return "bot", str(line.file), _told(found)
    return line.level, f"the {env_tiers.place(line.level, bot, line.file)}", found.value


class Line(NamedTuple):
    """A line that gives a bot a value for one name: where it is, and whether it is empty. Never the value."""

    level: str
    #: None for a line of a wider level that does not win.
    file: Path | None
    empty: bool
    #: The bot, for a line that no other one can have.
    owner: str = ""


def lines_giving(context, bot: str, name: str, found) -> list[Line]:
    """Every line that gives ``bot`` a value for ``name``, the one that wins first: a Claude settings file's, then
    fleet.yaml's, then those of its levels. ``found`` is what the bot resolves the last two to."""
    paths = context.paths
    lines = [Line(SETTINGS, path, not given) for path, given in _in_settings(context, bot, name)]
    if found is None:
        return lines
    own = {**dict.fromkeys(env_tiers.IN_FLEET_YAML, paths.fleet_yaml), "bot": paths.bot_runtime(bot) / ".env"}
    for level, has_value in reversed(found.assignments or ((found.tier, bool(found.value)),)):
        if level == "root" and lines and lines[-1].level == "fleet" and paths.fleet_config_dir == paths.root:
            continue  # a fleet in the installation's own folder has one file for both
        file = found.path if level == found.tier and found.path else own.get(level)
        lines.append(Line(level, file, not has_value, bot if level in own else ""))
    return lines


def _in_settings(context, bot: str, name: str) -> list[tuple[Path, str]]:
    """The Claude settings files that give ``bot`` a value for ``name``, the one that wins first, each with that."""
    files = _settings_files(context.fleet.bots[bot], context.fleet, context.paths)
    return [(path, str(given)) for path in reversed(files) if (given := _settings_env(path).get(name)) is not None]


def in_settings(context, bot: str, name: str) -> tuple[Path, str] | None:
    """The Claude settings file that gives ``bot`` a value for ``name``, the one that wins, and that value."""
    return next(iter(_in_settings(context, bot, name)), None)


#: What to do about a key that was typed where a name goes. A shell keeps that in its history.
KEY_TYPED = "If a key was in what you just typed, create another one at its provider and save that"


def bots_using(plan, name: str, done: str, besides=(), bot: str | None = None, reads=None, by: str = "that name") -> list[str]:
    """The bots that use ``name``, by a ``FleetPlan`` or by ``reads`` from one, or ``bot`` alone. A name that none uses is
    refused, without being repeated since it may be a value typed in the wrong place; ``done`` is what so was not done, and
    ``by`` says which of several names it is. The refusal names the keys that they do use, with those of ``besides``."""
    reads = {one: names for one, names in (plan.reads if reads is None else reads).items() if bot in (None, one)}
    if users := [one for one in sorted(reads) if name in reads[one]]:
        return users
    needs = [plan.needs[one] for one in reads]
    known = sorted({need.name for one in needs for need in one}.union(besides))
    unread = sorted({tool for one in needs for tool in getattr(one, "unread", {})})
    who, theirs = (f"{bot} reads no", "it reads") if bot else (f"no bot of {plan.fleet.name} reads a", "its bots read")
    raise CommandFailure(
        "not_found", f"{who} key by {by}, so nothing was {done}",
        hint=(f"{theirs} {', '.join(known) or 'no key'}. A connector just added to fleet.yaml counts "
              f"once that is applied with {APPLY_SETTINGS}")
        + (f". Which keys these tools read cannot be told: {', '.join(unread)}" if unread else "")
        + (f". {KEY_TYPED}" if by != "that name" else ""))


def refuse_another_teams_bot(config, bot: str | None) -> None:
    """Refuse a ``bot`` that the fleet does not have, without repeating what was typed."""
    if bot is not None and bot not in config.bots:
        raise CommandFailure("not_found", f"{config.name} has no bot by that name",
                             hint=f"its bots are {', '.join(sorted(config.bots))}")


class Reading(NamedTuple):
    """What a change of a key at one level is worked out from, read once for all that change there."""

    context: Any
    #: `declared_and_resolved`, with every tool readable.
    declared: dict
    plan: Any
    #: The level that is changed, and the less specific ones, the least specific first.
    level: env_tiers.EnvTier
    wider: list[env_tiers.EnvTier]
    #: The names of the keys each bot uses.
    uses: dict[str, set[str]]
    #: The same, with the name that a Telegram bot's channel has its token under.
    reads: dict[str, set[str]]
    #: The bot whose own level that is, or None for the fleet's.
    bot: str | None
    #: Whether every team of the installation reads the file of ``level``.
    of_all_teams: bool

    def also(self, name: str) -> tuple[Reader, ...]:
        """Those of other teams that get ``name`` from the same file."""
        return tuple(_other_teams(self.context, name, self.level.path)) if self.of_all_teams else ()


def read_for(*, root: Path, fleet: str | None, names: list[str], bot: str | None) -> Reading:
    """Read what a change of ``names`` for the whole fleet, or for ``bot`` alone, is worked out from.

    Refuses a name that no key can have, a bot that is not the fleet's, and a tool that cannot be read: then which
    bots use a key is not known."""
    context, _origin = resolve_operation_scope(root=root, fleet=fleet)
    paths, config = context.paths, context.fleet
    for refusal in filter(None, map(dotenv.name_refusal, names)):
        raise CommandFailure("invalid_argument", refusal, hint=KEY_TYPED)
    refuse_another_teams_bot(config, bot)
    declared = declared_and_resolved(config, paths)
    for one, (needs, _values) in declared.items():
        for why in getattr(needs, "unread", {}).values():
            raise DeclarationsUnreadable(one, ValueError(why))
    plan = plan_fleet(paths, config, declared=declared)
    uses, reads = plan.reads, plan.reads
    for target in plan.targets:
        if target.service == "telegram":  # one with no name of its own for its token declares none
            uses[target.bot].add(target.key)
            reads[target.bot] |= {target.key, TELEGRAM_PLUGIN_TOKEN_VAR}  # which start-bot.sh gives every channel
    tiers = env_tiers.read_tiers(paths, bot_name=bot, fleet_name=config.name)
    at = next(at for at, tier in enumerate(tiers) if tier.tier == ("fleet" if bot is None else "bot"))
    if tiers[at].path is None:
        raise CommandFailure("conflict", f"{config.name} has no folder of its own to save a key in")
    # A fleet in the installation's own folder has one file for two levels, and the other teams read it as the second.
    wider = [tier for tier in tiers[:at] if tier.path != tiers[at].path]
    return Reading(context, declared, plan, tiers[at], wider, uses, reads, bot, len(wider) < at)


def _other_teams(context, name: str, path: Path) -> list[Reader]:
    """The bots of the installation's other teams that get ``name`` from ``path``, the installation's own file, or will once
    it is saved there, and those for which that is not known."""
    from .key_listing import _used_for

    contexts, found = _sessions(context.paths.root)[0], []
    if not contexts:
        return [Reader("another team", why="the teams could not be looked up")]
    for team in contexts:
        paths, fleet = team.paths, team.fleet
        if fleet.name == context.fleet.name:
            continue
        try:
            declared = declared_and_resolved(fleet, paths)
            plan = plan_fleet(paths, fleet, declared=declared)
        except (DeclarationsUnreadable, env_tiers.ResolverUnavailable):
            found.append(Reader(f"the team {fleet.name}", why="its keys cannot be read"))
            continue
        for bot, (needs, values) in declared.items():
            line = next(iter(lines_giving(team, bot, name, values.get(name))), None)
            if line is not None and line.file != path and line.level != "host":  # one that wins over that file's
                continue
            who, targets = f"{bot} of {fleet.name}", [target for target in plan.targets if target.bot == bot]
            if uses := _used_for(name, needs, targets) | ({"Telegram"} if bot in gets_the_plugins(declared, targets, name)
                                                          else set()):
                found.append(Reader(who, (fleet.name, bot), " and ".join(sorted(uses))))
            elif unread := getattr(needs, "unread", None):
                found.append(Reader(who, why=f"which keys its tool {min(unread)} reads cannot be told"))
    return found


def begin_set(*, root: Path, fleet: str | None, names: list[str], bot: str | None = None) -> KeyChanges:
    """What saving ``names`` for the whole fleet, or for ``bot`` alone, would touch. Changes nothing.

    Refuses, before anybody is asked for a value, a name no bot reads, without repeating it since it
    may be a value typed in the wrong place, and a level file that could not take a key, or whose
    shell would stop before it. One that is refused refuses them all.
    """
    reading = read_for(root=root, fleet=fleet, names=names, bot=bot)
    return KeyChanges([_set_change(reading, name, "that name" if len(names) == 1 else f"the name in place {names.index(name) + 1}")
                       for name in dict.fromkeys(names)], reading)


def _set_change(reading: Reading, name: str, by: str = "that name", need=None) -> KeyChange:
    """The change of one key that ``begin_set`` is asked for. With ``need``, which declares it, no bot has to use it yet."""
    context, declared, plan, level, wider, uses, reads, bot, _all_teams = reading
    config, targets = context.fleet, plan.targets
    ahead = need is not None and not any(name in uses[one] for one in uses if bot in (None, one))
    users = [] if ahead else bots_using(plan, name, "changed", bot=bot, reads=uses, by=by)
    values = {one: declared[one][1].get(name) for one in users}
    at_bot = {one: line for one, found in values.items() if (line := _own_line(context, one, name, found, level.tier))}
    bots = tuple(one for one in users if one not in at_bot)
    needs = [need] if ahead else [one for theirs, _values in declared.values() for one in theirs if one.name == name]
    # A Telegram bot whose own variable is unset runs with the token in its channel's folder.
    tokens = {target.bot: channel_token(config.bots[target.bot]) for target in targets
              if target.bot in values and target.key == name and target.service == "telegram"
              and not getattr(values[target.bot], "value", "")}
    at = {tier.tier: found for tier in (*wider, level) if (found := env_tiers.cascade([tier]).get(name))}
    here, before = at.pop(level.tier, None), list(at.values())
    was = here or (before[-1] if before else None)
    was = None if was is None or was.empty else was
    is_file = name.endswith("_PATH") and bool(needs) and all(need.secret for need in needs)
    plainly = _plain_path if is_file else _plainly
    told = was and plainly(dotenv.written(was.path).get(name, ""))
    old, unclear = {told, *tokens.values()} - {"", None}, None
    if was and told is None:
        unclear = was.path, _bare(was.value)
    # Each line goes, and a bot can have started before the last one was written. No bot settles what an earlier one gave.
    lines = dotenv.lines_for(level.path, name)
    gave = [plainly(line) for line in lines]
    old |= {*gave} - {"", None}
    if None in gave[:-1]:
        unclear = level.path, None
    for one, token in tokens.items():
        if token is None:
            unclear = _channel_file(config.bots[one]), None
    dotenv.set_key(level.path, name, "x", check_only=True)
    stops = _shell_stops_at(level.path, name)
    if stops is not None and at:  # an empty line hides nothing, but a shell takes it like any other
        raise _unread(level.path, name, stops, list(at)[-1])
    return (KeyFileChange if is_file else KeyChange)(
        context, name, level.path, bots, **own_lines(at_bot), channel=channels(targets, name), reads=reads, old=old,
        unclear=unclear, level=level.tier, bot=bot, also=reading.also(name), provider=plan.session,
        shared=tuple(tier.path for tier in wider if bot), ahead=ahead, lines=lines,
        hides=tuple(tier for tier, found in at.items() if not found.empty),
        replaces=bool(here and not here.empty), what="key" if _names_a_key(name, needs) else "value",
        is_address=name in key_addresses.names(context.paths, declared), is_open=_is_open(context.paths, needs),
        forms=key_addresses.forms(context.paths, needs),
        **({"now": told} if is_file else {}))


def channels(targets, name: str) -> frozenset[str]:
    """The Telegram bots whose token ``name`` is, by their own name for it or by the one that every channel reads."""
    return frozenset(target.bot for target in targets if target.service == "telegram"
                     and name in (target.key, TELEGRAM_PLUGIN_TOKEN_VAR))


def gets_the_plugins(declared: dict, targets, name: str) -> set[str]:
    """The Telegram bots with an empty variable of their own, when ``name`` is the plugin's: start-bot.sh gives a channel
    that one, as the levels have it, where the bot's own has no value."""
    return {target.bot for target in targets if target.service == "telegram" and name == TELEGRAM_PLUGIN_TOKEN_VAR
            and unset(declared[target.bot][1].get(target.key))}


def own_lines(at_bot: dict[str, tuple[str, str, str | None]]) -> dict[str, dict[str, str]]:
    """The fields of a ``KeyChange`` that say what lines of their own its bots have, by ``_own_line`` for each."""
    return dict(own={one: place for one, (_, place, value) in at_bot.items() if value != ""},
                blank={one: place for one, (_, place, value) in at_bot.items() if value == ""},
                own_values={one: value for one, (_, _, value) in at_bot.items() if value},
                source={one: source for one, (source, _, _) in at_bot.items()})


def _unread(path: Path, name: str, stops: int, other: str) -> CommandFailure:
    """The refusal when something above ``name`` stops a bot's shell and a less specific level has the name too.

    A bot gets each key twice: from ``start-bot.sh``, which reads the levels row by row and gets past
    such a line, then from its session's own shell, which does not. The shell's word is the last, so
    the bot would run with the other level's value while every check reads this one. With no such
    value, the first reading stands and nothing is wrong.
    """
    what, repair = stopped_shell(path, name, stops)
    return CommandFailure(
        "conflict", f"{what}, so the bots would run with the {other} level's {name}, not the one saved here; "
                    "nothing was changed", hint=f"{repair}; then run the command again")


def stopped_shell(path: Path, name: str, stops: int) -> tuple[str, str]:
    """What ``_shell_stops_at`` found, in words, and what repairs it. An empty line below it takes nothing away until a
    shell reaches it, so whatever key that is for, it goes first."""
    first = "first delete each line below {} that has a name and no value, unless that is meant to take the key away; then "
    if stops:
        return (f"line {stops} of {path} stops a bot's shell from reading the lines below it",
                first.format(f"line {stops}") + f"put single quotes around the value on line {stops}, or delete line {stops} "
                "if no bot needs it")
    return (f"something in {path}, above the line for {name}, has no end, such as an if or a brace, and stops a bot's "
            "shell from reading that line", first.format("it") + "end it, or delete it")
