"""One locally approved Claude CLI setup-token sign-in; secrets never leave this host.

The recognizer is pinned to inspected public distribution bytes, not a private
OAuth API. PTY contents, pasted codes and tokens are memory-only. A persisted
interrupted attempt is uncertain and can never be dispatched again.

One attempt is current at a time. A new attempt ID replaces it only after an
ending that proves its code never reached the CLI (``RETRYABLE``), so at most one
attempt per approval ever receives a code, and at most one token can be minted.
"""
from __future__ import annotations

import codecs
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from ..command_result import CommandFailure
from ..dotenv import set_key
from .owner_access import AccessDenied, AccessUnavailable

# Only this inspected public native artifact is supported. A version string is
# not sufficient; additions require independent distribution/source inspection.
SUPPORTED = {
    "84590fefe6338be9087f5814b61f9a54c5f21524163a4c127cb5a808e31009f2": "2.1.325",  # Darwin arm64
    "7b6e484b1989a5a14a4b354709ccc8672518a3ec5b9ccd7981fc6254327fde67": "2.1.325",  # Linux arm64 glibc
    "0dc4f4a9a165fc60746d7ae8489712e5fc352f1e7ad4eb22e7141bd0812eb0cf": "2.1.325",  # Linux x86_64 glibc
}
# Attempt length; codes are taken until CODE_MARGIN before it. CONVERSATION_SECONDS must cover it
# and CALL_LIMIT follows from that (a relation test checks both). The website begins a sign-in only
# on a session that outlives the conversation, with 15 s for admission.
SECONDS = 600
ENTER_DELAY = 0.25  # seconds between delivering the code and pressing Enter
# Each attempt stages its own verified executable copy (roughly 350 MiB). Its worker
# removes it once its own child is reaped (every ending but unknown), and Try again
# removes a replaced attempt's copy that is still there (discard_binary), so no copy
# normally outlives its attempt. Ten attempts per setup approval give a slow
# sign-in room to finish, and bound the copies to about 3.5 GiB if every removal failed.
# A link approval counts only its own attempts (a new approval starts a new count); the
# team approval's count is every attempt on the computer, as it always was.
MAX_ATTEMPTS = 10
# The (state, reason) endings after which a new attempt may replace the current one,
# and then only when the persisted record also says no code was delivered
# (code_delivered is 0; a NULL from the single-attempt table never qualifies).
# The worker writes a terminal row as its final act, after reaping its child; a reap
# it cannot prove records unknown/child_quiet_unproven instead. needs_attention/timeout
# is raised in the wait loop, before any token is read or stored, and with no code
# delivered the CLI never had what it needs to mint one. cancelled/effect_uncertain
# (Cancel, or a conversation that drained) has the same proof: with no code delivered
# no token can exist, and the worker reaped its child before writing it; a cancel
# after a code has code_delivered 1. cancelled/service_stopped is that same ending when the
# process running the sign-in was told to stop, as when the tab that began it over SSH
# closes: the worker reaped its child and wrote the row itself. Every other ending keeps the single attempt:
# provider_failed and the output refusals would recur; changed files and
# credential_already_present need the computer; environment_*
# can follow a minted token; boundary_or_process_failure names no cause; unknown
# (child_quiet_unproven, interrupted) cannot rule out a live child.
RETRYABLE = frozenset({("needs_attention", "timeout"), ("cancelled", "effect_uncertain"),
                       ("cancelled", "service_stopped")})
# A code is taken only while at least this many seconds of the attempt remain, so a
# late code cannot be cut off mid-exchange by the timeout (a token the provider may
# have minted but this host never stored); the reported expires_at is that cutoff. An
# attempt with no code taken by then ends as a timeout at once, so Try again is
# offered without a dead wait.
CODE_MARGIN = 20
# The longest a replacing sign-in's trial may take. It is held back from the code window as well,
# so a late code leaves time to try the new sign-in and save it.
TRIAL_SECONDS = 60
# For a sign-in over the run that asked (LinkApproval.over_run), the longest the check and the save may take
# after its code was handed to Claude. The run ends with them, also when its line broke or an update waits for it.
FINISH_SECONDS = 120
# A begin needs at least this long for a code inside the approval's remaining time,
# or it would only spend an attempt (and its executable copy).
MIN_CODE_WINDOW = 30
_LEGACY_COLUMNS = ["attempt_id","generation","state","reason"]  # the single-attempt table
_RETRY_COLUMNS = _LEGACY_COLUMNS + ["code_delivered","retired"]  # the table before the refusal detail
_COLUMNS = _RETRY_COLUMNS + ["detail"]
_SHAPES = (_LEGACY_COLUMNS, _RETRY_COLUMNS, _COLUMNS)  # oldest first; ProviderSignin._schema answers with the index
_DETAIL_SHAPE = _SHAPES.index(_COLUMNS)  # the shape that has the detail column
MAX_OUTPUT = 131072
_ROUTING = ("PATH","TMPDIR","XDG_CONFIG_HOME","XDG_CACHE_HOME","XDG_STATE_HOME","XDG_DATA_HOME",
    "HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","NO_PROXY","http_proxy","https_proxy","all_proxy","no_proxy",
    "SSL_CERT_FILE","SSL_CERT_DIR","NODE_EXTRA_CA_CERTS")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{40,4096}\Z")
_SCOPE_FIELDS = {"binary", "sha256", "version", "home", "account_directory", "environment"}
_TERMINAL = {"connected", "needs_attention", "cancelled", "unknown"}


# The closed vocabulary of a refusal's detail: the NAME of the rule that refused the
# reply. These forms are the whole of it. Each is fixed ASCII words; a few add a value
# read from the refused control sequence itself. The reader takes everything after an
# escape as that sequence until a letter ends it, so such a value can be printed text
# that followed a stray escape. Each is therefore held to a small set, and the most a
# detail can ever hold of the reply is one ASCII letter and 16 ASCII digits or
# punctuation marks of what followed an escape character:
#   0xNN  an unhandled control character below 32, as two hex digits
#   X     the one character after ESC, only when it is printable ASCII (else "other")
#   F     a CSI's final ASCII letter ("csi malformed" may also name "~", which ends a CSI too)
#   B     what stood between "ESC [" and F in a CSI of an unexpected form: ASCII digits and
#         punctuation only (space written as _), at most 16 characters
#   P     a CSI's parameter string: digits ; ? > < = only, at most 16 characters
#   N     an erase mode, a number within the CSI bound
# refusal_detail() below is the only place a detail string is built, and it returns
# nothing DETAIL does not match. A detail is kept with its attempt (setup_provider.detail)
# for someone at the computer; it is never put in a status, a response, a frame or a log line.
_DETAIL_FORMS = (
    r"utf8",                                   # unsupported_output: undecodable bytes
    r"control 0x[01][0-9a-f]",                 # a control character that is not handled
    r"escape (?:[!-~]|other)",                 # an escape that is not CSI, OSC or a handled one
    r"csi malformed(?: [A-Za-z~](?: [!-?_]{1,16})?)?",  # not the expected CSI form: F, then B
    r"csi private [?><=][0-9;]{0,15} [A-Za-z]",  # a ? > < or = CSI outside the allowed sets: P, then F
    r"csi range",                              # a number above the bound
    r"csi [KJ] [0-9]{1,4}",                    # an erase mode that is not handled
    r"csi final [A-Za-z](?: [0-9;]{1,16})?",   # a final letter that is not handled: F, then a short P
    r"token shape",                            # the success text, with a value that is not a token
    r"token changed", r"url changed",          # ambiguous_output
    r"bytes", r"escape length",                # output_limit
    r"exit 0 without token",                   # unsupported_output: status 0 and no success text
)
DETAIL = re.compile("(?:" + "|".join(_DETAIL_FORMS) + r")\Z")


def refusal_detail(rule, *values):
    """Build one detail of the vocabulary above; the only place a detail string is made.

    ``rule`` is a fixed phrase written at the call, never data. A value outside its safe
    set is dropped with any after it (the form without it); None when no form is left.
    """
    parts = [rule, *(value for value in values if isinstance(value, str) and value)]
    while parts:
        text = " ".join(parts)
        if DETAIL.fullmatch(text): return text
        parts.pop()
    return None


class SigninRefused(AccessDenied):
    """Finite redacted failure category, never a provider error or output.

    ``detail`` is None or one refusal_detail() value. It is carried beside the category,
    never in it: ``str(exc)`` and ``code`` stay the category alone.
    """
    def __init__(self, code, detail=None):
        super().__init__(code)
        self.detail = detail if isinstance(detail, str) and DETAIL.fullmatch(detail) else None


def _node(info):
    return (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode),
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _private_directory(path):
    if not path.is_absolute() or path.resolve() != path:
        raise SigninRefused("private_path_changed")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise SigninRefused("private_path_changed")


def _open_file(path, *, executable=False, public_source=False):
    """Public software may be hard-linked; callers must hash it before use.

    Credential files and the private executable copy always remain single-link.
    The complete source node, including link count, is still bound through copy.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink < 1
                or info.st_nlink != 1 and not (executable and public_source)
                or info.st_uid not in ({0, os.getuid()} if executable else {os.getuid()})
                or (info.st_mode & 0o022 if executable else stat.S_IMODE(info.st_mode) != 0o600)
                or executable and not info.st_mode & 0o111 or not executable and info.st_size > 65536
                or _node(info) != _node(path.lstat())):
            raise SigninRefused("file_binding_changed")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def approved_scope(binary, root, account_directory):
    """Local metadata/software read only; no invocation or credential-body read."""
    root = Path(root)
    _private_directory(root)
    home = Path.home()
    profile = Path(account_directory or home / ".claude")
    if not profile.is_absolute() or profile.resolve() != profile or not profile.is_dir():
        raise SigninRefused("profile_changed")
    path = Path(binary).resolve(strict=True)
    fd, before = _open_file(path, executable=True, public_source=True)
    try:
        with os.fdopen(os.dup(fd), "rb") as stream:
            hasher=hashlib.sha256()
            for chunk in iter(lambda:stream.read(1024*1024),b""): hasher.update(chunk)
            digest=hasher.hexdigest()
        if _node(before) != _node(os.fstat(fd)) or _node(before) != _node(path.lstat()) or digest not in SUPPORTED:
            raise SigninRefused("unsupported_provider")
    finally:
        os.close(fd)
    env = root / ".env"
    fd, _ = _open_file(env)
    os.close(fd)
    return {"binary": str(path), "sha256": digest, "version": SUPPORTED[digest], "home": str(home),
            "account_directory": str(profile), "environment": str(env)}


def scope_shape(value):
    return (isinstance(value, dict) and set(value) == _SCOPE_FIELDS
            and all(isinstance(v, str) and v and len(v) <= 4096 for v in value.values())
            and value["sha256"] in SUPPORTED and value["version"] == SUPPORTED[value["sha256"]]
            and all(Path(value[k]).is_absolute() for k in ("binary", "home", "account_directory", "environment")))


def check_scope(scope, root):
    if not scope_shape(scope) or scope["environment"] != str(root / ".env") or scope["home"] != str(Path.home()):
        raise SigninRefused("scope_changed")
    if approved_scope(scope["binary"], root, scope["account_directory"]) != scope:
        raise SigninRefused("scope_changed")


def manual_url(value):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        return False
    try:
        url = urlsplit(value)
        fields = parse_qs(url.query, strict_parsing=True)
        required = {"code", "client_id", "response_type", "redirect_uri", "scope", "code_challenge", "code_challenge_method", "state"}
        return (url.scheme == "https" and url.netloc == "claude.com" and url.path == "/cai/oauth/authorize"
                and not url.fragment and set(fields) in (required, required | {"orgUUID"})
                and all(len(v) == 1 for v in fields.values()) and fields["code"] == ["true"]
                and fields["response_type"] == ["code"] and fields["scope"] == ["user:inference"]
                and fields["redirect_uri"] == ["https://platform.claude.com/oauth/code/callback"]
                and fields["code_challenge_method"] == ["S256"]
                and re.fullmatch(r"[A-Za-z0-9_-]{43}", fields["code_challenge"][0]) is not None
                and re.fullmatch(r"[A-Za-z0-9_-]{16,256}", fields["state"][0]) is not None
                and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", fields["client_id"][0]) is not None)
    except (ValueError, KeyError):
        return False


# Presentation-only DEC private modes Claude 2.1.325 sets/resets: cursor
# visibility, focus reporting, alternate screen, bracketed paste, theme reports.
_PRIVATE_MODES = frozenset({"25", "1004", "1049", "2004", "2031"})
# Unanswered queries (kitty keyboard, XTVERSION, primary device attributes)
# and the full-screen scroll-region reset; none changes the modelled screen.
_IGNORED_CSI = frozenset({("?", "u"), (">", "q"), (">0", "q"), ("", "c"), ("0", "c"), ("", "r")})
# Keyboard-mode switch-offs: they stop a way of reporting key presses to the program and
# never change what the screen shows. XTMODKEYS reset, "CSI > 4 m": Claude 2.1.325 sends it
# once the code is entered (seen on a real sign-in through the refusal detail
# "csi private >4 m"); "CSI > 4 ; 0 m" is the same reset written out. The kitty keyboard
# protocol's pop, "CSI < [n] u", is its twin, sent on the same way out; it has not been
# seen from Claude here. The forms that turn a reporting mode ON stay refused
# ("CSI > 4 ; 1-2 m", kitty push "CSI > n u" and set "CSI = n ; m u"): after one of
# those the program would expect keys in another encoding than the bytes typed here.
_KEYBOARD_MODES = re.compile(r"(?:>4(?:;0)?m|<[0-9]{0,2}u)\Z")
# Mouse reporting and its encodings (X10, normal, highlight, button, any-motion; UTF-8, SGR,
# urxvt, SGR-pixel). On its way out, after the code, Claude switches these OFF:
# "CSI ? 1016 l" was seen on a real sign-in through the refusal detail, and a capture of the
# program's own exit showed it followed by 1006, 1003, 1002 and 1000. Switching mouse
# reporting off never changes what the screen shows; 9, 1001, 1005 and 1015 are the rest of
# the same family and have not been seen. Switching any of them ON stays refused.
_MOUSE_MODES = frozenset({"9", "1000", "1001", "1002", "1003", "1005", "1006", "1015", "1016"})
# Line wrap back ON, "CSI ? 7 h", comes in the same exit. It is the default this screen
# already models (see feed: a full row wraps). Line wrap OFF stays refused.
_AUTOWRAP = frozenset({"7"})


class TokenScreen:
    """Bounded private screen for the inspected Ink output, never a terminal API."""
    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._escape = ""
        self._rows = [[] for _ in range(64)]
        self._row = self._col = self._bytes = 0
        self._saved = (0, 0)
        self.url = None
        self._candidate = None

    def __repr__(self):
        return "<private Claude sign-in screen>"

    def _csi(self, value):
        match = re.fullmatch(r"\x1b\[([?><=]?[0-9;]*)([A-Za-z])", value)
        if not match:
            body = value[2:-1].replace(" ", "_")  # digits and punctuation only, or it is left out
            raise SigninRefused("unsupported_output", refusal_detail("csi malformed", value[-1], body))
        raw, final = match.groups()
        if (raw, final) in _IGNORED_CSI:
            return
        if raw[:1] == "?" and final in "hl":
            modes = set(raw[1:].split(";"))
            if (modes <= _PRIVATE_MODES or final == "l" and modes <= _MOUSE_MODES
                    or final == "h" and modes == _AUTOWRAP):
                return
        if _KEYBOARD_MODES.match(raw + final):
            return
        if raw[:1] in {"?", ">", "<", "="}:
            raise SigninRefused("unsupported_output", refusal_detail("csi private", raw[:16], final))
        numbers = [int(v or 0) for v in raw.split(";")]
        if any(v > 4096 for v in numbers):
            raise SigninRefused("unsupported_output", refusal_detail("csi range"))
        n = numbers[0] or 1
        if final == "m": return  # Color only; never expose the underlying bytes.
        if final == "A": self._row = max(0, self._row - n)
        elif final == "B": self._row = min(63, self._row + n)
        elif final == "C": self._col = min(4095, self._col + n)
        elif final == "D": self._col = max(0, self._col - n)
        elif final == "G": self._col = min(4095, n - 1)
        elif final in {"H", "f"}: self._row, self._col = min(63, n-1), min(4095, max(1, numbers[1] if len(numbers)>1 else 1)-1)
        elif final == "K":
            if numbers[0] == 2: self._rows[self._row] = []
            elif numbers[0] == 0: self._rows[self._row] = self._rows[self._row][:self._col]
            elif numbers[0] == 1:
                row = self._rows[self._row]
                row[:self._col+1] = [" "] * min(len(row), self._col+1)
            else: raise SigninRefused("unsupported_output", refusal_detail("csi K", str(numbers[0])))
        elif final == "J":
            if numbers[0] == 2: self._rows = [[] for _ in range(64)]
            elif numbers[0] == 0:
                self._rows[self._row] = self._rows[self._row][:self._col]
                self._rows[self._row+1:] = [[] for _ in range(63-self._row)]
            else: raise SigninRefused("unsupported_output", refusal_detail("csi J", str(numbers[0])))
        elif final not in {"h", "l"}: raise SigninRefused("unsupported_output", refusal_detail("csi final", final, raw))

    def feed(self, data):
        self._bytes += len(data)
        if self._bytes > MAX_OUTPUT: raise SigninRefused("output_limit", refusal_detail("bytes"))
        try: text = self._decoder.decode(data)
        except UnicodeError: raise SigninRefused("unsupported_output", refusal_detail("utf8")) from None
        for c in text:
            if self._escape:
                self._escape += c
                if len(self._escape) > 8192: raise SigninRefused("output_limit", refusal_detail("escape length"))
                if self._escape.startswith("\x1b]"):
                    if c == "\x07" or self._escape.endswith("\x1b\\"):
                        payload = self._escape[2:-1] if c == "\x07" else self._escape[2:-2]
                        link = re.fullmatch(r"8;(?:id=[A-Za-z0-9_.-]{1,128})?;(.*)", payload, re.S)
                        url = link.group(1) if link else None
                        if url and manual_url(url):
                            if self.url is not None and self.url != url: raise SigninRefused("ambiguous_output", refusal_detail("url changed"))
                            self.url = url
                        self._escape = ""
                elif self._escape.startswith("\x1b["):
                    if c.isalpha() or c == "~": self._csi(self._escape); self._escape = ""
                elif self._escape == "\x1b7": self._saved = (self._row, self._col); self._escape = ""  # DECSC
                elif self._escape == "\x1b8": self._row, self._col = self._saved; self._escape = ""  # DECRC
                elif self._escape == "\x1b(": pass  # Awaiting the G0 character set designator.
                elif self._escape == "\x1b(B": self._escape = ""  # G0 = US-ASCII; nothing to model.
                else:
                    after = self._escape[1]  # the one character after ESC, and nothing that follows it
                    raise SigninRefused("unsupported_output", refusal_detail("escape", after if "!" <= after <= "~" else "other"))
                continue
            if c == "\x1b": self._escape = c
            elif c == "\r": self._col = 0
            elif c == "\n":
                self._row += 1
                if self._row == 64: self._rows.pop(0); self._rows.append([]); self._row = 63
            elif c == "\b": self._col = max(0, self._col-1)
            elif c in "\x07\x0f": pass  # Bell; shift-in to the (US-ASCII) G0 set.
            elif ord(c) < 32: raise SigninRefused("unsupported_output", refusal_detail("control", "0x%02x" % ord(c)))
            else:
                row = self._rows[self._row]
                while len(row) <= self._col: row.append(" ")
                row[self._col] = c
                self._col += 1
                if self._col >= 4096: self._col = 0; self._row = min(63, self._row+1)
        candidate = self.token()
        if candidate:
            if self._candidate and candidate != self._candidate: raise SigninRefused("ambiguous_output", refusal_detail("token changed"))
            self._candidate = candidate

    def token(self):
        text = "\n".join("".join(row).rstrip() for row in self._rows)
        marker = "Long-lived authentication token created successfully!"
        if marker not in text: return self._candidate
        matches = re.findall(r"Long-lived authentication token created successfully!\s*Your OAuth token \(valid for[^\n]*\):\s*([A-Za-z0-9_.\-\s]+?)\s*Store this token securely\. You won't be able to see it again\.", text)
        values = {re.sub(r"\s", "", item) for item in matches}
        if len(values) > 1: raise SigninRefused("ambiguous_output", refusal_detail("token changed"))
        if values:
            value = values.pop()
            if not _TOKEN.fullmatch(value): raise SigninRefused("unsupported_output", refusal_detail("token shape"))
            return value
        return self._candidate


def _lines(text):
    """The file's lines as a shell and ``dotenv.set_key`` split them: at newlines alone."""
    return [line.removesuffix("\r") for line in text.split("\n")]


def _environment_format(text, *, replaces=False):
    if any(ord(c)<32 and c not in "\r\n" for c in text): raise SigninRefused("environment_format")
    for line in _lines(text):
        # The shared writer also counts a sign-in line that only other readers' line breaks set apart.
        if any(re.match(r"\s*(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN\s*=", row) for row in line.splitlines()[1:]):
            raise SigninRefused("environment_format")
        if not line.strip(" ") or line.lstrip(" ").startswith("#"): continue
        match = re.fullmatch(r"(?:export )?([A-Za-z_][A-Za-z0-9_]*)=(?:'[^'\r\n]*'|\"[^\"$`\\\r\n]*\"|[^\s'\"`$\\;|&()<>#\r\n]*)", line)
        if not match: raise SigninRefused("environment_format")
        if match[1] == "CLAUDE_CODE_OAUTH_TOKEN" and not replaces: raise SigninRefused("credential_already_present")


def _refuse_link(env):
    """A link, or one file under two names, may be shared: saving would split it, so a person has to look."""
    info=env.lstat()
    if stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink>1: raise SigninRefused("environment_link")


def environment_ready(root, *, replaces=False):
    """Can the sign-in write ``.env``? A saved sign-in line refuses, unless the approval says it is replaced."""
    _refuse_link(root/".env")
    fd,before=_open_file(root/".env")
    try:
        raw=os.read(fd,65537)
        try: _environment_format(raw.decode("utf-8"),replaces=replaces)
        except UnicodeError: raise SigninRefused("environment_format") from None
        if _node(before)!=_node(os.fstat(fd)) or _node(before)!=_node((root/".env").lstat()):
            raise SigninRefused("environment_changed")
    finally: os.close(fd)


def replacement_ready(root, installation):
    """May a page offer to replace the saved sign-in? The quick checks ``_link_claude`` makes before its card: a sign-in line to replace (an empty one too), every line readable, no sign-in under way, and no
    update in the way. The run checks Claude's own program too, and it, the writer and begin each check again."""
    from ..standalone.installation import InstallationError, _check_maintenance
    try:
        environment_ready(root)
        return False  # nothing to replace: a first sign-in
    except SigninRefused as exc:
        if exc.code!="credential_already_present": return False
    except OSError: return False
    try:
        environment_ready(root,replaces=True)
        _check_maintenance(installation,native=True)
        return not signin_running(root)
    except (SigninRefused,InstallationError,AccessUnavailable,OSError): return False


def saved_signin(root):
    """Is a Claude sign-in saved in ``.env``? ``linked``, ``not_linked`` or ``unknown``. Never returns the value.

    ``linked``: a sign-in line with a value. ``not_linked``: no file, no such line, or an empty value
    (``CLAUDE_CODE_OAUTH_TOKEN=``, ``''`` or ``""``); an API key or Claude's own login files are not this line.
    ``unknown``: there is a file, but it could not be read, is not a single-link regular file of this user with
    mode 0600 and at most 64 KiB, changed while read, or has a line before the sign-in line that cannot be read.
    """
    try: fd,before=_open_file(root/".env")
    except FileNotFoundError: return "not_linked"
    except (SigninRefused,OSError): return "unknown"
    try:
        raw=os.read(fd,65537)
        if _node(before)!=_node(os.fstat(fd)) or _node(before)!=_node((root/".env").lstat()): return "unknown"
    except OSError: return "unknown"
    finally: os.close(fd)
    try: _environment_format(raw.decode("utf-8"))
    except UnicodeError: return "unknown"
    except SigninRefused as exc:
        if exc.code!="credential_already_present": return "unknown"
        # The check stopped at the first sign-in line, which it read as well formed: that line decides.
        for line in _lines(raw.decode("utf-8")):
            match=re.fullmatch(r"(?:export )?CLAUDE_CODE_OAUTH_TOKEN=(.*)",line)
            if match: return "linked" if match[1] not in ("","''",'""') else "not_linked"
    return "not_linked"


def environment_linked(root):
    """Is a sign-in known to be saved? For a check that must refuse when it cannot tell."""
    return saved_signin(root)=="linked"


# One short question asked with a replacing sign-in before it is saved, in a folder of its own: no
# tools, connectors, history or settings of this account take part. Settings an administrator made
# for the whole computer may still apply, as they do for every bot on it.
_TRIAL = ("-p", "Reply with OK.", "--output-format", "json", "--model", "haiku", "--tools", "",
          "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence")
_TRIAL_FOLDER = "claude-trial-"


def trial_refusal(code, output):
    """Why the trial's sign-in may not be saved, or None when Claude answered with it.

    ``new_signin_refused``: Claude turned it down. ``new_signin_untested``: no answer either way
    (offline, overloaded, an account at its limit, or output this cannot read)."""
    try: result=json.loads(output)
    except (ValueError,RecursionError): return "new_signin_untested"
    if not isinstance(result,dict) or result.get("type")!="result": return "new_signin_untested"
    if code==0 and result.get("is_error") is False: return None
    return "new_signin_refused" if result.get("api_error_status") in (401,403) else "new_signin_untested"


def _trial_ended(process):
    """Has the trial's Claude exited? It is left unreaped, so its group's id stays its own for ``_end_trial``.
    A Mac's Python before 3.13 cannot look without reaping; the sign-in that has a trial runs on Linux only."""
    if process.returncode is not None or not hasattr(os,"waitid"): return process.poll() is not None
    return os.waitid(os.P_PID,process.pid,os.WEXITED|os.WNOWAIT|os.WNOHANG) is not None


def _end_trial(process):
    """Stop the trial's Claude and whatever it started and left running: all of them hold the new sign-in.
    Nothing in the trial is worth a gentler end. A process that began a session of its own is not reached."""
    if process.returncode is not None: return
    if hasattr(os,"waitid") or process.poll() is None:
        try: os.killpg(process.pid,signal.SIGKILL)
        except (ProcessLookupError,PermissionError): pass  # Darwin's words for a group that is exiting
    process.wait(timeout=2)


def store_token(root, token, admit, replaces=False, waiting=None):
    """Save the sign-in as the one line that holds it in ``.env``; every other line keeps its bytes and order.

    ``dotenv.set_key`` writes it in one step: a reader, or a crash, finds the whole old file or the whole new
    one. ``admit`` is asked under that file's lock, and then the file and its folder are looked at once more.
    ``replaces``: the approval was for a new sign-in in
    place of the saved one; without it a saved one refuses. ``waiting`` is ``set_key``'s: called while another
    program holds the file's lock, and ends the wait by raising."""
    if not _TOKEN.fullmatch(token): raise SigninRefused("unsupported_output", refusal_detail("token shape"))
    env = root/".env"
    def last_check():
        admit()
        _private_directory(root)
        environment_ready(root, replaces=replaces)
    _private_directory(root)
    environment_ready(root, replaces=replaces)  # a file that is missing or refused gets no lock file beside it
    try: set_key(env, "CLAUDE_CODE_OAUTH_TOKEN", token, last_check=last_check, waiting=waiting)
    except CommandFailure:
        _refuse_link(env)
        raise SigninRefused("environment_changed") from None  # its words can name a path


ATTEMPT_DIRECTORY = "claude-signin-"  # + attempt ID, under staging(root)


def staging(root):
    """The private directory holding each attempt's staged executable copy."""
    return root/'state/provider-signin'


def stage_binary(parent, scope, attempt, source_fd, before):
    """Pin a public executable copy; an updater cannot swap the installed path.

    One nonsecret copy per attempt, never a credential or PTY log.
    No unverified executable path is used after the original descriptor read.
    """
    _private_directory(parent)
    directory=parent/(ATTEMPT_DIRECTORY+attempt)
    directory.mkdir(mode=0o700)  # Exclusive: a retired ID is never admitted again (begin), so no attempt is replayed.
    try:
        _private_directory(directory)
        target=directory/"claude"
        fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        digest=hashlib.sha256()
        try:
            os.lseek(source_fd,0,os.SEEK_SET)
            while True:
                data=os.read(source_fd,1024*1024)
                if not data: break
                digest.update(data)
                pending=memoryview(data)
                while pending:
                    written=os.write(fd,pending)
                    if not written: raise SigninRefused("artifact_copy_failed")
                    pending=pending[written:]
            os.fsync(fd)
            if (digest.hexdigest()!=scope['sha256'] or _node(before)!=_node(os.fstat(source_fd))
                    or _node(before)!=_node(Path(scope['binary']).lstat())):
                raise SigninRefused("unsupported_provider")
            os.fchmod(fd,0o500)
        finally: os.close(fd)
        pinned,info=_open_file(target,executable=True)
    except BaseException:
        discard_binary(parent,attempt)  # only what this call just created; it never raises
        raise
    return target,pinned,info


def discard_binary(parent, attempt):
    """Best effort: remove an ended attempt's staged copy and its directory.

    Only once the attempt's own child is reaped (or never started). Nothing is followed. Only a single-link regular file this
    account owns is removed, then the directory if that left it empty; anything
    else is left alone. It never raises.
    """
    try:
        from .owner_setup import _uuid  # the attempt-ID check begin's caller already applied
        if not _uuid(attempt): return
        _private_directory(parent)  # the same whole-path check stage_binary applies
        name=ATTEMPT_DIRECTORY+attempt
        parent_fd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            directory=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=parent_fd)
            try:
                try: info=os.stat("claude",dir_fd=directory,follow_symlinks=False)
                except FileNotFoundError: info=None  # an emptied directory is still removed
                if info is not None and stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and info.st_nlink==1:
                    os.unlink("claude",dir_fd=directory)
            finally: os.close(directory)
            os.rmdir(name,dir_fd=parent_fd)  # refused unless empty
        finally: os.close(parent_fd)
    except Exception: pass


# The sign-in lease: held while a link sign-in may be live, so any process (the guide's too) can
# tell. One private file per computer, under state/ beside staging(root) and the preview lease;
# it is never removed (removing a lock file races with a process opening it). Only the link path
# takes it: begin, just before it inserts a new link attempt, inside its write transaction; the
# worker closes it after its last write. Every flock on it is non-blocking. The operating system
# releases it when its holder closes it or dies, so a crash leaves a file that reads as free.
SIGNIN_LEASE = "provider-signin.lock"


def _lease_path(root):
    state = Path(root) / "state"
    if state.resolve() != state.absolute():
        raise AccessUnavailable("sign-in state directory is not a plain directory")
    return state / SIGNIN_LEASE


def _private_lease(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise AccessUnavailable("sign-in lease is not a private regular file")


def take_lease(root, attempt):
    """The sign-in lease for a new link attempt, open and held; None while another holder has it.

    Tried non-blocking, 50 times 0.01 seconds apart (a probe holds it only for an instant), never
    waiting on it. The holder's attempt ID is written into the file for the record; no rule reads it.
    """
    try:
        fd = os.open(_lease_path(root), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    except OSError:
        raise AccessUnavailable("sign-in lease cannot be opened") from None
    held = False
    try:
        _private_lease(fd)
        for tries in range(50):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); held = True; break
            except BlockingIOError:
                if tries < 49: time.sleep(0.01)
        if held:
            os.ftruncate(fd, 0)
            os.pwrite(fd, attempt.encode("ascii") + b"\n", 0)
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def signin_running(root):
    """Is the sign-in lease held by any process? True held, False free (or never made). Never blocks.

    Anything else, a link, another owner, a second name, a mode other than 0600 or an error, refuses
    with AccessUnavailable: it never reads as free.
    """
    try:
        fd = os.open(_lease_path(root), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return False  # begin makes it before any attempt it covers
    except OSError:
        raise AccessUnavailable("sign-in lease cannot be read") from None
    try:
        _private_lease(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            raise AccessUnavailable("sign-in lease cannot be read") from None
        return False
    finally:
        os.close(fd)


def held_refusal(root, current):
    """For a sign-in lease just read as held: the refusal it gives over ``current``, or None once it is free.

    ``current`` is the current attempt's row, or None. Held over no attempt, or over a starting or waiting
    one: ``signin_live``. Held over an ``unknown``/``child_quiet_unproven`` attempt, whose worker keeps the
    lease until its process exits: ``signin_unconfirmed``. Held over any other ended attempt: a worker in
    another process can sit a few milliseconds between its last row and closing the lease, so the lease is
    probed again, up to 50 times 0.01 seconds apart (as take_lease tries it); free, None; still held,
    ``signin_unconfirmed``. The writer, begin and the computer run's link checks all decide with this.

    It sleeps where its caller stands, on purpose: the writer inside its ``BEGIN IMMEDIATE`` transaction,
    begin inside ``self._lock`` and its ``BEGIN IMMEDIATE`` transaction. No new attempt can be committed
    while they wait, which is what makes "released means ended" safe there. (The computer run reads the
    row in its own short read and so reads it again afterwards.) The bound is 0.5 seconds; under begin's
    lock about 2 seconds at worst, with ``_settled``'s 1-second join and ``take_lease``'s 0.5 seconds of
    tries. It cannot deadlock: a worker closes its lease after leaving ``self._lock`` and after its last
    row has committed, needing neither the lock nor a database write to do it.
    """
    if current is None or current["state"] not in _TERMINAL:
        return "signin_live"
    if (current["state"], current["reason"]) != ("unknown", "child_quiet_unproven"):
        for _ in range(50):
            time.sleep(0.01)
            if not signin_running(root):
                return None
    return "signin_unconfirmed"


# A link approval: one yes, on a started computer, to Claude sign-ins for a short time. It is its
# own record (setup_link), never a team approval (setup_grant): any setup_grant row makes the
# computer read as set up to the computer run, and an older core reads only the team tables.
LINK_UNUSED_SECONDS = 900  # the window in which a first sign-in must begin (begin's check; spent once a row has its generation)
LINK_SECONDS = 1500  # the whole approval: a sign-in begun at the end of that window keeps its full time
_LINK_FIELDS = frozenset({"generation", "binding_snapshot", "installation", "source_revision", "provider_signin",
                          "created_at", "unused_until", "expires_at"})
_LINK_MARKS = frozenset({"replaces", "over_run"})  # in the record only when true
_TEAM_TABLES = frozenset({"setup_metadata", "setup_grant", "setup_previews"})


@dataclass(frozen=True)
class LinkApproval:
    """The setup_link row. The worker reads generation, installation, source_revision,
    provider_signin and expires_at, the names a team approval has, so it reads either."""
    generation: str
    binding_snapshot: str
    installation: str
    source_revision: str
    provider_signin: dict
    created_at: float
    unused_until: float
    expires_at: float
    replaces: bool = False  # the card said a saved sign-in is replaced, and the person said yes to that
    over_run: bool = False  # for the run that asked alone: no session can use, see or cancel its sign-ins


def _names(conn):
    """Every name in the database's schema, of any kind, as the team setup's own table test reads them."""
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}


def team_retained(access, conn):
    """A team approval or Launch is retained: the computer run's own test for ``use_full_guide``.

    Reads only the database. With none of the team tables there is nothing to read; with some but
    not all, every team read raises AccessUnavailable, and so does this one.
    """
    if not _names(conn) & _TEAM_TABLES:
        return False
    from .owner_setup import OwnerSetup
    retained = OwnerSetup(access)._retained_state(conn)
    return retained.state != "absent" or retained.launch_id is not None


def signin_state(access, installation, *, here):
    """How Claude is signed in on this computer: ``state``, ``link`` and, only where they apply, ``signed_out_since`` and
    ``can_replace``, as ``SetupEngine.state`` describes its ``provider`` part. ``here``: this is a computer the newer setup
    started. Reads only; nothing of the sign-in itself, nor of whose it is."""
    from ..claude_signin import computer_signed_out
    from .owner_setup import _linux
    from .sampler import discover_bot_dirs

    root, link = access.root, "not_here"
    if here and _linux():
        try:
            with access._connection() as conn:
                if not team_retained(access, conn):
                    link = "available"
        except (AccessDenied, AccessUnavailable):
            pass  # a team setup that cannot be read is not this road
    state, since = saved_signin(root), {}
    try:
        refused = computer_signed_out(root, [path for _, _, path in discover_bot_dirs(root)]) if state == "linked" else None
    except OSError:
        refused = None  # a bot's folder that cannot be listed says nothing of the sign-in
    if refused is not None:
        state, since = "signed_out", {"signed_out_since": refused["since"]}
    can_replace = link == "available" and replacement_ready(root, installation)
    return {"state": state, **since, "link": link, **({"can_replace": True} if can_replace else {})}


def signin_told(access, installation):
    """``host.claude`` of the overview: the ``state`` and ``can_replace`` that the setup read tells, for a page whose
    session may not ask that one. None when it can't be told."""
    from .owner_source import STARTED, start_state

    if installation is None:
        return None
    try:
        found = signin_state(access, installation, here=start_state(access.root, installation) in STARTED)
    except Exception:  # whatever is wrong with it, the rest of the overview still answers
        return None
    return {"state": found["state"], "can_replace": "can_replace" in found}


def link_snapshot(approval):
    value = asdict(approval)
    for mark in _LINK_MARKS:
        if not value[mark]:
            del value[mark]  # an ordinary approval's record is what it always was
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def link_approval(snapshot):
    """The approval a setup_link snapshot holds, checked as a team approval is; AccessUnavailable otherwise."""
    from .owner_setup import _uuid
    try:
        value = json.loads(snapshot)
    except (TypeError, ValueError):
        raise AccessUnavailable() from None
    if (not isinstance(value, dict) or set(value) - _LINK_MARKS != _LINK_FIELDS
            or any(value.get(mark, True) is not True for mark in _LINK_MARKS)):
        raise AccessUnavailable()
    times = (value["created_at"], value["unused_until"], value["expires_at"])
    if (not _uuid(value["generation"]) or not isinstance(value["binding_snapshot"], str)
            or not isinstance(value["installation"], str) or not isinstance(value["source_revision"], str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value["source_revision"])
            or not scope_shape(value["provider_signin"])
            or not all(type(item) in (int, float) and math.isfinite(item) for item in times)
            or value["unused_until"] - value["created_at"] != LINK_UNUSED_SECONDS
            or value["expires_at"] - value["created_at"] != LINK_SECONDS):
        raise AccessUnavailable()
    return LinkApproval(**value)


class LinkStore:
    """The link approval's record and its doors: ``write`` after the person's yes, ``authorize`` for each call."""
    def __init__(self, access):
        self.access = access
        self.connected = access.connected()

    @staticmethod
    def _read(conn):
        """The stored approval; None with no setup_link table or no row."""
        if "setup_link" not in _names(conn):
            return None
        rows = conn.execute("SELECT singleton,snapshot FROM setup_link").fetchall()
        if not rows:
            return None
        if len(rows) != 1 or rows[0]["singleton"] != 1:
            raise AccessUnavailable()
        return link_approval(rows[0]["snapshot"])

    def standing(self):
        """The connection the run's cards are about to be shown under, for ``write``."""
        with self.access._connection() as conn:
            return self.connected.standing(conn)

    def write(self, scope, *, under, replaces=False, over_run=False, ends=None):
        """Record one link approval for ``scope`` (``approved_scope``'s answer) and return it.

        ``under``: ``standing`` from before the first card was shown; another connection since refuses.
        ``replaces``: the card told the person that the saved sign-in is replaced. ``over_run``: the sign-ins are
        this run's alone. ``ends``: the attempt of another such run that the card named. This write ends it, and only
        while no code was handed to Claude under it: ``_mark_delivered`` reads this row in a write transaction of its
        own, so exactly one of the two comes first and the other refuses.

        Called only by the computer run with the link intent, after the person's yes. One write
        transaction; its checks run in this order, and a refusal writes nothing. It never touches a
        setup_grant or setup_provider row.
        """
        from .owner_setup import managed_setup
        from .owner_source import STARTED, start_state
        if not scope_shape(scope):
            raise AccessDenied("setup_denied")
        with self.access._connection(write=True) as conn:
            if self.connected.standing(conn) != under:  # L1, L2: the owner and the active binding, unchanged
                raise AccessDenied("setup_denied")
            package = managed_setup(self.access.root)  # L3: the installation and the active revision
            if team_retained(self.access, conn):  # L4: today's guide set this computer up
                raise AccessDenied("use_full_guide")
            if start_state(self.access.root, package.installation) not in STARTED:  # L5
                raise AccessDenied("not_started")
            if ends is not None:
                before, current = self._read(conn), ProviderSignin._current(conn)[0]
                if (before is None or not before.over_run or current is None or current["attempt_id"] != ends
                        or current["generation"] != before.generation or current["code_delivered"] != 0):
                    raise AccessDenied("signin_live")
            elif signin_running(self.access.root):  # L6: a sign-in may be live
                current = ProviderSignin._current(conn)[0] if "setup_provider" in _names(conn) else None
                # L6b: held over an ended row, in practice a child whose reap went unproven and whose
                # worker keeps the lease until its process exits. Not a live sign-in to resume. A lease
                # released within held_refusal's probes was a worker closing it after its last row.
                refusal = held_refusal(self.access.root, current)
                if refusal is not None:
                    raise AccessDenied(refusal)
            # L7: a starting or waiting row here, with the lease free, has ended (its worker is gone).
            # It is left as it is; nothing to refuse.
            ProviderSignin.initialize(conn)
            now = self.access._now()
            approval = LinkApproval(str(uuid4()), under[1], str(package.installation.directory),
                                    package.source_revision, scope, now, now + LINK_UNUSED_SECONDS, now + LINK_SECONDS,
                                    replaces, over_run)
            snapshot = link_snapshot(approval)
            if link_approval(snapshot) != approval:
                raise AccessUnavailable()
            conn.execute("CREATE TABLE IF NOT EXISTS setup_link(singleton INTEGER PRIMARY KEY CHECK(singleton=1),snapshot TEXT NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO setup_link VALUES(1,?)", (snapshot,))
        return approval

    def earlier(self):
        """The current attempt of the last approval for a run's own sign-in, for the next run's card; None without
        one, or once that approval's time is over. Its row says what is known: one whose process is gone before
        it wrote an ending reads ``unknown``."""
        with self.access._connection() as conn:
            try:
                approval = self._read(conn)
            except AccessUnavailable:
                return None  # a record this version can't read: the next yes takes its place
            if approval is None or not approval.over_run or "setup_provider" not in _names(conn):
                return None
            row, _ = ProviderSignin._current(conn)
            # Asked inside this read: no worker can write its ending meanwhile, and it holds the lease until it has.
            gone = row is not None and row["state"] not in _TERMINAL and not signin_running(self.access.root)
        if row is None or row["generation"] != approval.generation or self.access._now() >= approval.expires_at:
            return None
        state, reason = ("unknown", "interrupted") if gone else (row["state"], row["reason"])
        return {"attempt_id": row["attempt_id"], "state": state, "reason": reason, "code_sent": row["code_delivered"] == 1}

    def stands(self, conn, approval):
        """Refuse unless a run's own approval still stands, in the caller's transaction: it is the stored one, for
        exactly the owner and workspace link its card named, in its time, and no team was set up since."""
        from .owner_source import source_host_uid
        stored = self._read(conn)
        if stored != approval or not approval.over_run:
            raise AccessDenied("setup_denied" if stored is None else "continued_elsewhere")
        if (self.connected.standing(conn)[1] != approval.binding_snapshot
                or json.loads(approval.binding_snapshot)["owner"]["host_uid"] != source_host_uid(self.access.root)
                or not approval.created_at <= self.access._now() < approval.expires_at
                or team_retained(self.access, conn)):
            raise AccessDenied("setup_denied")

    def authorize(self, reader, *, expected=None, effects=False):
        """Admit a call under the link approval, with the team approval's fences; returns it.

        Reads only the database (and the computer's ID, as the team admission does): the worker
        calls it about every 0.1 seconds, so it never reads ``start_state``. ``effects`` is the
        team store's signature; a link approval has no Launch to fence.
        """
        from .owner_connected import OwnerConnected
        from .owner_source import source_host_uid
        host = source_host_uid(self.access.root)
        with self.access._connection() as conn:
            admission = self.connected._admit(conn, reader.token, reader.principal, host,  # A1
                self.access.workspace()._active_binding(conn, reader.principal).operational_origin)
            approval = self._read(conn)  # A3: a row that does not read raises
            if approval is None:  # A2
                raise AccessDenied("setup_not_allowed")
            if (approval.over_run  # a run's own: no session has a part in it
                    or approval.binding_snapshot != OwnerConnected._snapshot(admission.binding)  # A4
                    or not approval.created_at <= self.access._now() < approval.expires_at
                    or expected is not None and approval != expected):
                raise AccessDenied("setup_denied")
            if team_retained(self.access, conn):  # A5
                raise AccessDenied("setup_denied")
            return approval


class ProviderSignin:
    """One current attempt bound to one SetupEngine; no restart recovery.

    Only a RETRYABLE ending admits a successor attempt ID (``begin``).
    """
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._thread = None
        self._cancel = threading.Event()
        self._code = None
        self._attempt = None
        self._url = None
        self._closed = False  # set by shutdown: this process starts no successor
        self._finishing = False  # a run's own sign-in handed its code over: the check and the save go first
        self._expires_at = None  # whole host-clock seconds: the last moment a code is taken
        self._code_until = None  # the same cutoff on the monotonic clock, which code() enforces
        self.link = LinkStore(store.access)
        self._kept = []  # sign-in leases of children whose reap went unproven: held until this process exits

    def store_for(self, grant):
        """The store that admits ``grant``: the link store for a link approval, else the team store."""
        return self.link if type(grant) is LinkApproval else self.store

    @staticmethod
    def _replaces(grant):
        """Only a link approval can replace a saved sign-in; a team approval never does."""
        return type(grant) is LinkApproval and grant.replaces

    @staticmethod
    def signin_running(root):
        return signin_running(root)

    @staticmethod
    def initialize(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS setup_provider(attempt_id TEXT PRIMARY KEY,generation TEXT NOT NULL,state TEXT NOT NULL,reason TEXT,code_delivered INTEGER,retired INTEGER NOT NULL DEFAULT 0,detail TEXT)")
        ProviderSignin._migrate(conn)

    @staticmethod
    def _schema(conn):
        """Which table this is, oldest first: 0 the single-attempt table, 1 the table
        before the refusal detail, 2 the current one. Only 0 lacks code_delivered and retired."""
        columns=[row[1] for row in conn.execute("PRAGMA table_info(setup_provider)")]
        if columns not in _SHAPES: raise AccessUnavailable()
        return _SHAPES.index(columns)

    @staticmethod
    def _migrate(conn):
        """Upgrade only inside a write transaction (allow, begin); reads accept every shape.

        A row from the single-attempt table never recorded whether its code was
        delivered, so it keeps NULL there, which no retry accepts. A row from before
        the refusal detail keeps NULL there: nothing about its reply was ever stored.
        """
        shape = ProviderSignin._schema(conn)
        if not shape:
            conn.execute("ALTER TABLE setup_provider ADD COLUMN code_delivered INTEGER")
            conn.execute("ALTER TABLE setup_provider ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
        if shape != _DETAIL_SHAPE:
            conn.execute("ALTER TABLE setup_provider ADD COLUMN detail TEXT")
            if ProviderSignin._schema(conn) != _DETAIL_SHAPE: raise AccessUnavailable()

    @staticmethod
    def _current(conn):
        """The one current (unretired) row or None, and how many attempts exist."""
        extra = "code_delivered,retired" if ProviderSignin._schema(conn) else "NULL AS code_delivered,0 AS retired"
        rows = conn.execute("SELECT attempt_id,generation,state,reason,"+extra+" FROM setup_provider").fetchall()
        current = [row for row in rows if row['retired'] == 0]
        if (len(current)>1 or rows and not current
                or any(row['retired'] not in (0,1) or row['code_delivered'] not in (None,0,1) for row in rows)):
            raise AccessUnavailable()
        return (current[0] if current else None), len(rows)

    def _row(self, conn, grant, attempt):
        row,_ = self._current(conn)
        if row is None or row['attempt_id'] != attempt or row['generation'] != grant.generation:
            raise AccessDenied("signin_original_attempt_required")
        return row

    def _set(self, grant, attempt, state, reason=None, detail=None):
        with self.store.access._connection(write=True) as conn:
            self._row(conn,grant,attempt)
            conn.execute("UPDATE setup_provider SET state=?,reason=? WHERE attempt_id=?", (state,reason,attempt))
            # The rule behind a refused reply, else NULL; stored here and read back by nothing
            # (status names its own keys). A worker runs only after begin upgraded the table;
            # were the column missing all the same, the ending above is still written.
            if self._schema(conn) == _DETAIL_SHAPE:
                conn.execute("UPDATE setup_provider SET detail=? WHERE attempt_id=?", (detail,attempt))

    def _mark_delivered(self, grant, attempt):
        # Committed before the first code byte reaches the CLI: from then on a token may
        # exist, and no restart can read this attempt as one whose code was never sent.
        with self.store.access._connection(write=True) as conn:
            self._row(conn,grant,attempt)
            if self._over_run(grant): self.link.stands(conn,grant)  # another run's yes may have ended this one
            if not self._schema(conn): raise AccessUnavailable()
            conn.execute("UPDATE setup_provider SET code_delivered=1 WHERE attempt_id=?", (attempt,))

    @staticmethod
    def _attempts(conn, grant, total):
        """The attempts a retry counts: a link approval's own (rows with its generation), else ``total``, every row."""
        if type(grant) is not LinkApproval:
            return total
        return conn.execute("SELECT COUNT(*) FROM setup_provider WHERE generation=?", (grant.generation,)).fetchone()[0]

    @staticmethod
    def _retryable(row, attempts):
        """The record's half of a retry: a RETRYABLE ending, no code delivered, attempts left."""
        return (row['state'],row['reason']) in RETRYABLE and row['code_delivered'] == 0 and attempts < MAX_ATTEMPTS

    def _room(self, grant):
        """Does the approval leave a useful code window for a new attempt? Begin and status share it."""
        return grant.expires_at-self.store.access._now() >= self._margin(grant)+MIN_CODE_WINDOW

    def _margin(self, grant):
        """The seconds kept free after the last moment a code is taken: a replacing sign-in is also tried."""
        return CODE_MARGIN+(TRIAL_SECONDS if self._replaces(grant) else 0)

    def _settled(self, attempt):
        """Under the lock, for a row read as terminal: has this process's worker returned?

        A terminal row is its worker's final write, so at most the thread's own return
        is still pending; it needs nothing this lock guards, and the join is bounded.
        """
        thread = self._thread
        if (thread is not None and thread.is_alive() and self._attempt == attempt
                and thread is not threading.current_thread()):
            thread.join(timeout=1)
        return thread is None or not thread.is_alive()

    @staticmethod
    def _over_run(grant):
        """Is this the approval of a run that signs in itself? Then no session is asked for: the run's own line is it."""
        return type(grant) is LinkApproval and grant.over_run

    def _admit(self, reader, grant, *, native=True):
        if self._over_run(grant):
            with self.store.access._connection() as conn: self.link.stands(conn,grant)
            # An update that only waits for this run stops nothing once a code was handed over: it can't change
            # anything while this process holds the computer's runtime lock.
            native=native and not self._finishing
        else: self.store_for(grant).authorize(reader,expected=grant,effects=True)
        from .owner_setup import managed_setup
        package=managed_setup(self.store.access.root,grant)
        from ..standalone.installation import _check_maintenance
        _check_maintenance(package.installation,native=native)

    @contextmanager
    def _runtime(self,reader,grant):
        from ..standalone.installation import _native_lock, _runtime_lock, _check_maintenance, Installation
        installation=Installation(Path(grant.installation),self.store.access.root)
        fd=(_runtime_lock if self._finishing else _native_lock)(installation)
        try:
            self._admit(reader,grant)
            _check_maintenance(installation,native=not self._finishing)
            yield
        finally: os.close(fd)

    def _let_go(self, reader, grant, deadline):
        """Under the worker's lock, while another program holds the ``.env`` file's: nothing is saved yet, so
        let a cancel, a status read or a shutdown have the lock for a moment, then go on only if the sign-in may."""
        self._lock.release()
        try: self._cancel.wait(0.1)
        finally: self._lock.acquire()
        if self._cancel.is_set(): raise SigninRefused("effect_uncertain")
        self._admit(reader,grant)
        if time.monotonic()>=deadline: raise SigninRefused("environment_busy")

    def begin(self, reader, grant, attempt):
        with self._lock:
            self._admit(reader,grant)
            lease = None  # a link attempt's sign-in lease, until its worker owns it
            try:
                started, replaces, current, lease = self._begin(reader, grant, attempt)
                if started:
                    # Only after the commit, so a refused or rolled-back admission leaves no worker.
                    if replaces:
                        # A fresh event: the ended attempt's may be set (Cancel or a drain), and a set
                        # event would stop the new worker at once. Nothing of its link or code carries over.
                        self._cancel = threading.Event()
                        self._code = self._url = self._expires_at = self._code_until = None
                    self._finishing = False
                    self._attempt = attempt
                    self._thread = threading.Thread(target=self._run,args=(reader,grant,attempt),
                                                    kwargs={"lease":lease} if lease is not None else {},daemon=False)
                    self._thread.start()
                    lease = None  # its worker's now: closed after its last write
                    if replaces: discard_binary(staging(self.store.access.root),current['attempt_id'])  # fallback: a copy its worker left
            finally:
                if lease is not None: os.close(lease)  # refused, rolled back or never started: released at once
            return self.status(reader,grant,attempt)

    def _begin(self, reader, grant, attempt):
        """begin's write transaction: (started, replaces, the current row, a link attempt's lease or None)."""
        started = replaces = False  # set only inside the committed admission below
        lease = None
        try:
            with self.store.access._connection(write=True) as conn:
                self._migrate(conn)
                current,attempts = self._current(conn)
                if current is not None and current['attempt_id'] == attempt:
                    self._row(conn,grant,attempt)  # Original identity is retained even after a restart.
                else:
                    link = type(grant) is LinkApproval
                    if link: attempts = self._link_begin(conn, grant, current)
                    if current is not None:
                        # Another ID replaces the current attempt only after a RETRYABLE ending
                        # with no worker of it still running here, and never reuses a retired ID.
                        # The persisted terminal row is the proof for a worker in another process.
                        # A link approval also replaces another approval's attempt once it has ended
                        # (_link_begin proved that, or refused).
                        other = link and current['generation'] != grant.generation
                        if (not other and (current['generation'] != grant.generation or not self._retryable(current,attempts))
                                or not self._settled(current['attempt_id'])
                                or conn.execute("SELECT 1 FROM setup_provider WHERE attempt_id=?", (attempt,)).fetchone()):
                            raise AccessDenied("signin_original_attempt_required")
                        if self._closed: raise AccessUnavailable()
                    if not self._room(grant):
                        raise AccessDenied("signin_approval_ending")  # refused before anything is staged
                    check_scope(grant.provider_signin,self.store.access.root)
                    # A saved credential refuses any attempt but one approved to replace it.
                    environment_ready(self.store.access.root,replaces=self._replaces(grant))
                    if link:
                        # Taken inside this transaction, just before the insert: a link write runs wholly
                        # before it (and this begin finds its approval replaced) or wholly after (and sees it held).
                        lease = take_lease(self.store.access.root, attempt)
                        if lease is None:
                            raise AccessDenied("signin_unconfirmed" if current is not None and current['state'] in _TERMINAL
                                               else "signin_original_attempt_required")
                        # A crash can leave these. With the lease held no worker uses one; a trial whose worker
                        # was killed may still be ending, and can save nothing.
                        for left in staging(self.store.access.root).glob(_TRIAL_FOLDER+"*"): shutil.rmtree(left,ignore_errors=True)
                    if current is not None:
                        conn.execute("UPDATE setup_provider SET retired=1 WHERE attempt_id=?", (current['attempt_id'],))
                    conn.execute("INSERT INTO setup_provider VALUES(?,?,?,NULL,0,0,NULL)", (attempt,grant.generation,"starting"))
                    started, replaces = True, current is not None
        except BaseException:
            if lease is not None: os.close(lease)
            raise
        return started, replaces, current, lease

    def _link_begin(self, conn, grant, current):
        """Begin's link checks, on the path that inserts, inside its write transaction, in this order.

        The approval read again (a link write after the admission replaced it: setup_denied); the
        unused window, while no attempt has this generation (setup_denied, as an expired approval);
        the computer is started (not_started; with the writer, the only start_state reads of a link
        sign-in); then the current attempt. A held lease over an ended row is a child whose reap went
        unproven, or a worker not yet past its last close (held_refusal probes again for that one, any
        process's): signin_unconfirmed while it stays held. So is
        this process's own quiet child. Another approval's attempt that has not ended is signin_live:
        ended is a terminal row, or a starting or waiting one whose lease is free and whose worker is
        not this process's. Returns this approval's attempt count, which its cap counts.
        """
        from .owner_setup import managed_setup
        from .owner_source import STARTED, start_state
        root = self.store.access.root
        if LinkStore._read(conn) != grant:
            raise AccessDenied("setup_denied")
        attempts = self._attempts(conn, grant, None)
        if not attempts and self.store.access._now() >= grant.unused_until:
            raise AccessDenied("setup_denied")
        if start_state(root, managed_setup(root, grant).installation) not in STARTED:
            raise AccessDenied("not_started")
        if current is not None:
            if current['state'] in _TERMINAL:
                self._settled(current['attempt_id'])  # this process's worker, if it wrote the row, has closed its lease
                quiet = (current['state'], current['reason']) == ("unknown", "child_quiet_unproven")
                if quiet and current['attempt_id'] == self._attempt or signin_running(root) and held_refusal(root, current):
                    raise AccessDenied("signin_unconfirmed")
            elif current['generation'] != grant.generation:
                mine = (current['attempt_id'] == self._attempt and self._thread is not None and self._thread.is_alive())
                if mine or signin_running(root):
                    raise AccessDenied("signin_live")
        return attempts

    def status(self, reader, grant, attempt, *, native=True):
        self._admit(reader,grant,native=native)
        with self._lock, self.store.access._connection() as conn:
            row = self._row(conn,grant,attempt)
            state, reason = row['state'], row['reason']
            if state not in _TERMINAL and (attempt != self._attempt or self._thread is None or not self._thread.is_alive()):
                state,reason = "unknown","interrupted"
            result = {"attempt_id":attempt,"generation":grant.generation,"state":state,"reason":reason}
            if state == "waiting" and self._url:
                result["url"] = self._url
                # The deadline the worker enforces, so the browser shows the host's own time.
                if self._expires_at is not None: result["expires_at"] = self._expires_at
            # Present only when begin would now admit a new attempt ID; begin re-checks it all.
            if self._retryable(row,self._attempts(conn,grant,self._current(conn)[1])) and self._room(grant) and self._settled(attempt):
                result["retryable"] = True
            return result

    def code(self, reader, grant, attempt, code):
        with self._lock:
            current = self.status(reader,grant,attempt)
            if (current['state'] != 'waiting' or self._code is not None or not self._url
                    or self._code_until is None or time.monotonic() >= self._code_until):
                raise AccessDenied("signin_code_unavailable")
            parts = code.split('#') if isinstance(code,str) else []
            state = parse_qs(urlsplit(self._url).query)['state'][0]
            if len(parts)!=2 or not re.fullmatch(r"[A-Za-z0-9_-]{1,2048}",parts[0]) or parts[1]!=state:
                raise AccessDenied("signin_code_invalid")
            self._code = code
        # A run's own sign-in is settled by its worker from here: another admission could only end what was accepted.
        return None if self._over_run(grant) else self.status(reader,grant,attempt)

    def cancel(self, reader, grant, attempt):
        with self._lock:
            self.status(reader,grant,attempt)  # Only the current attempt; a refusal ends here.
            # Set whatever its state (after the end it is inert), and taken with its worker
            # under one lock: a successor admitted later gets a fresh event. No close.
            self._cancel.set()
            thread=self._thread
        self._join(thread)
        return self.status(reader,grant,attempt)

    def outcome(self, grant, attempt):
        """Where an attempt of this process stands, asking for nothing: for the run that began it, which waits for
        its end and says it. Never a link or a code."""
        with self._lock, self.store.access._connection() as conn:
            row=self._row(conn,grant,attempt)
            state,reason=row['state'],row['reason']
            if state not in _TERMINAL and (self._thread is None or not self._thread.is_alive()): state,reason="unknown","interrupted"
        return {"state":state,"reason":reason,"code_sent":row['code_delivered']==1}

    def stop(self):
        """The person's Stop on a run's own sign-in: ends it wherever it is and waits for that. What was saved stays."""
        with self._lock:
            self._cancel.set()
            thread=self._thread
        self._join(thread)

    def shutdown(self):
        # The same lock orders cancellation against both effect admissions.
        # Never hold it while joining: the worker needs it to finish/drain.
        with self._lock:
            self._closed=True
            self._cancel.set()
            thread=self._thread
        self._join(thread)

    @staticmethod
    def _join(thread):
        if thread is not None and thread.ident is not None and thread is not threading.current_thread():
            thread.join()  # Worker has a finite deadline and bounded owned-child discharge.

    def summary(self, reader, grant):
        with self.store.access._connection() as conn:
            row,_=self._current(conn)
        return None if row is None else self.status(reader,grant,row["attempt_id"])

    def ready(self, reader, grant):
        # native=False: this read starts no process, and by Launch this approval's own prepared
        # Preview holds the update at quiesce, which fences only native starts.
        with self.store.access._connection() as conn:
            row,_=self._current(conn)
        if row is None or self.status(reader,grant,row['attempt_id'],native=False)['state'] != 'connected':
            raise AccessDenied("signin_not_complete")

    def _run(self, reader, grant, attempt, lease=None):
        process = None
        master = slave = binary_fd = staged_fd = None
        staged = staged_info = trial = answer = tried = None
        screen = TokenScreen()
        state,reason = "needs_attention","provider_failed"
        detail = None  # a refusal_detail(), only beside the output refusal that carried it
        try:
            self._admit(reader,grant)
            with self._lock:
                if self._cancel.is_set(): raise SigninRefused("effect_uncertain")
            scope=grant.provider_signin
            check_scope(scope,self.store.access.root)
            binary_fd,before=_open_file(Path(scope['binary']),executable=True,public_source=True)
            parent=staging(self.store.access.root)
            parent.mkdir(mode=0o700,exist_ok=True)
            staged,staged_fd,staged_info=stage_binary(parent,scope,attempt,binary_fd,before)
            master,slave=pty.openpty()
            fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',64,4096,0,0))
            env={key:os.environ[key] for key in _ROUTING if key in os.environ}
            env.update({"HOME":scope['home'],"CLAUDE_CONFIG_DIR":scope['account_directory'],
                 "BROWSER":"/usr/bin/true","TERM":"xterm-256color","NO_COLOR":"1","COLUMNS":"4096","LINES":"64",
                 "DISABLE_AUTOUPDATER":"1","CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC":"1"})
            self._admit(reader,grant)
            if _node(staged_info)!=_node(staged.lstat()): raise SigninRefused("unsupported_provider")
            with self._lock:
                if self._cancel.is_set(): raise SigninRefused("effect_uncertain")
                with self._runtime(reader,grant):
                    environment_ready(self.store.access.root,replaces=self._replaces(grant))
                    process=subprocess.Popen([str(staged),'setup-token'],cwd=self.store.access.root,env=env,
                        stdin=slave,stdout=slave,stderr=slave,start_new_session=True,close_fds=True)
            os.close(slave); slave=None
            # The code window closes _margin(grant) seconds before the attempt's timeout or the
            # approval's expiry (which also ends it). Host-clock time is read first and the
            # result floored, so the reported expiry is never later than the enforced cutoff.
            wall=self.store.access._now(); begun=time.monotonic()
            deadline=begun+SECONDS
            window=min(SECONDS,grant.expires_at-wall)-self._margin(grant)
            with self._lock: self._code_until,self._expires_at=begun+window,math.floor(wall+window)
            enter_at=None  # when the Enter after a delivered code is due
            delivered=False
            while True:
                if self._cancel.is_set(): state,reason="cancelled","effect_uncertain";break
                self._admit(reader,grant)  # Revocation/expiry stops the owned attempt, even with no browser polling.
                if time.monotonic()>=deadline: raise SigninRefused("timeout")
                if select.select([master],[],[],0.1)[0]:
                    try: data=os.read(master,16384)
                    except OSError as exc:
                        if exc.errno!=errno.EIO: raise
                        data=b''
                    if data: screen.feed(data)
                    elif process.poll() is not None: break
                with self._lock:
                    # select/admission above may have raced cancellation or
                    # revocation. Delivering the code can trigger token minting.
                    if self._cancel.is_set(): state,reason="cancelled","effect_uncertain";break
                    if not delivered and self._code is None and time.monotonic()>=self._code_until:
                        # No code can be taken any more and none was delivered: the same clean
                        # timeout now, rather than a waiting link nobody can use until the deadline.
                        raise SigninRefused("timeout")
                    if screen.url and not self._url:
                        self._url=screen.url; self._set(grant,attempt,"waiting")
                    if self._code is not None:
                        self._admit(reader,grant)
                        self._mark_delivered(grant,attempt)  # before any code byte reaches the CLI
                        delivered=True
                        if self._over_run(grant):
                            self._finishing=True
                            deadline=min(deadline,time.monotonic()+FINISH_SECONDS)
                        code,self._code=self._code,None
                        os.write(master,code.encode('ascii'))
                        code=None; enter_at=time.monotonic()+ENTER_DELAY
                        self._set(grant,attempt,"starting")
                    elif enter_at is not None and time.monotonic()>=enter_at:
                        # Claude's raw-mode prompt submits only on Enter (CR); LF never does. Enter goes
                        # as its own keypress after the code, so the code can't be read as pasted text.
                        self._admit(reader,grant)
                        os.write(master,b'\r'); enter_at=None
                if process.poll() is not None:
                    # Drain the remaining finite PTY output before extracting a token.
                    while select.select([master],[],[],0)[0]:
                        try: data=os.read(master,16384)
                        except OSError as exc:
                            if exc.errno!=errno.EIO: raise
                            break
                        if not data: break
                        screen.feed(data)
                    break
            if reason!='effect_uncertain':
                token=screen.token()
                if process.poll()==0 and token:
                    if self._replaces(grant):
                        # The saved sign-in stays until Claude has answered once with this one.
                        trial=tempfile.mkdtemp(prefix=_TRIAL_FOLDER,dir=parent)
                        answer=tempfile.TemporaryFile(dir=trial)
                        # Left to itself, Claude retries for minutes when it is offline or overloaded.
                        trial_env={key:value for key,value in env.items() if not key.startswith("XDG_")}
                        trial_env.update({"HOME":trial,"CLAUDE_CONFIG_DIR":trial,"CLAUDE_CODE_OAUTH_TOKEN":token,
                                          "CLAUDE_CODE_MAX_RETRIES":"1"})
                        with self._lock:
                            if self._cancel.is_set(): raise SigninRefused("effect_uncertain")
                            if _node(staged_info)!=_node(os.fstat(staged_fd)) or _node(staged_info)!=_node(staged.lstat()):
                                raise SigninRefused("unsupported_provider")
                            with self._runtime(reader,grant):
                                process=tried=subprocess.Popen([str(staged),*_TRIAL],cwd=trial,env=trial_env,
                                    stdin=subprocess.DEVNULL,stdout=answer,stderr=subprocess.DEVNULL,
                                    start_new_session=True,close_fds=True)
                        trial_ends=min(deadline,time.monotonic()+TRIAL_SECONDS)
                        while not _trial_ended(process):
                            if self._cancel.wait(0.1): raise SigninRefused("effect_uncertain")
                            self._admit(reader,grant)
                            if time.monotonic()>=trial_ends: raise SigninRefused("new_signin_untested")
                        _end_trial(process)
                        answer.seek(0)
                        refusal=trial_refusal(process.returncode,answer.read(65536))
                        if refusal is not None: raise SigninRefused(refusal)
                    with self._lock:
                        if self._cancel.is_set(): raise SigninRefused("effect_uncertain")
                        if _node(staged_info)!=_node(os.fstat(staged_fd)) or _node(staged_info)!=_node(staged.lstat()):
                            raise SigninRefused("unsupported_provider")
                        with self._runtime(reader,grant):
                            store_token(self.store.access.root,token,lambda:self._admit(reader,grant),self._replaces(grant),
                                        lambda _line:self._let_go(reader,grant,deadline))
                        # An admitted completed commit remains true even if a
                        # cancellation is accepted immediately after this lock.
                        token=None;state,reason="connected",None
                elif process.poll()==0: reason,detail="unsupported_output",refusal_detail("exit 0 without token")
        except SigninRefused as exc:
            reason,detail=str(exc),exc.detail
            if reason=="effect_uncertain" and self._cancel.is_set(): state="cancelled"
        except BaseException:
            # Provider text, code, output and filesystem exceptions are never serialized.
            state,reason="needs_attention","boundary_or_process_failure"
        finally:
            try:
                if tried is not None: _end_trial(tried)
                elif process is not None and process.poll() is None:
                    # The unreaped child pins the PID, and with it its group's id; never signal a
                    # replacement. A child that exits after the poll is a zombie, and on Darwin getpgid
                    # on one raises ESRCH. Its descendants may still hold its group (it started its own
                    # session), so signal the group by the child's id; ESRCH from killpg means it is
                    # empty, and Darwin reports EPERM for a group whose last members are exiting.
                    def signal_group(sig):
                        try: group=os.getpgid(process.pid)
                        except ProcessLookupError: group=None
                        if group not in (None,process.pid): return
                        try: os.killpg(process.pid,sig)
                        except ProcessLookupError: pass
                        except PermissionError:
                            if group is not None: raise
                    signal_group(signal.SIGTERM)
                    try: process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        if process.poll() is None: signal_group(signal.SIGKILL)
                        process.wait(timeout=2)
            except (OSError,subprocess.TimeoutExpired):
                state,reason,detail="unknown","child_quiet_unproven",None
            for fd in (slave,master,binary_fd,staged_fd):
                if fd is not None: os.close(fd)
            if answer is not None: answer.close()
            if trial is not None: shutil.rmtree(trial,ignore_errors=True)
            # Its own copy, child reaped above; before the terminal row, which stays the final write.
            if staged is not None and state!="unknown": discard_binary(staging(self.store.access.root),attempt)
            try:
                with self._lock:
                    if type(grant) is LinkApproval and (state,reason)==("cancelled","effect_uncertain") and self._closed:
                        reason="service_stopped"  # the service stopped it, not the person (a link attempt's word only)
                    self._code=self._url=self._expires_at=self._code_until=None
                    self._set(grant,attempt,state,reason,detail)
            finally:
                # A link attempt's lease: after the last write, and outside the lock, so a begin that
                # holds the lock never waits on it. A child whose reap went unproven may still run, so
                # its lease is kept, held until this process exits.
                if lease is not None:
                    if (state,reason)==("unknown","child_quiet_unproven"): self._kept.append(lease)
                    else: os.close(lease)
