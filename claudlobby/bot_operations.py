"""Committed-current bot enrollment and de-enrollment.

Committed configuration owns Git native placement and bot identity; the
transitional sealed path retains its activation placement. This module observes
one exact target before and after the existing native supervisor adapter acts. It never purges a bot or changes the
active roster, release selection, or retained actor bindings.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import atexit
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
from uuid import uuid4

from . import first_use, handoff_file, leave_alone, planned_restart, stop_request
from .supervision_inventory import _target
from .standalone.supervision_runtime import RuntimeEvidenceError, assert_quiescent, unit_start_budget
from .config import FleetConfig
from .config_plan import path_state
from .config_units import current_git_declarations
from .loader import parse_frontmatter
from .operation_context import resolve_operation_scope
from .runtime_admission import GitCurrentRuntime, RuntimeIdentity, mutation_admission
from .compact_request import (CompactRequestError, CompactRequestResult,
                              record_own_compaction)
from .stop_record import (StopRecordError, check_reason, clear_same_stop, clear_stop, read_stop, record_path,
                          write_stop)
from .supervision import build_supervision_spec
from .supervision_inventory import (Adapter, InventoryError, _catalog, collect_enrollment,
                                    read_bounded_regular, read_settled, remaining_processes)


_SELF_RESPONSE_WAIT_S = 30
# A KillMode=process bot unit reads stopped once its ExecStop returns, while the
# session it started (tmux, claude, MCP servers) is still exiting. The stop's
# quiet check waits this long for that session to leave the unit's cgroup (#2227).
_STOP_SETTLE_S = 30


class BotLifecycleError(RuntimeError):
    def __init__(self, reason: str, *, effect_attempted: bool = False,
                 unavailable: bool = False, release_id: str | None = None,
                 target: str | None = None, handoff_reason: str | None = None,
                 busy: bool = False, skip_reason: str | None = None,
                 stop_refused: bool = False, stop_on_record: bool = False,
                 source_revision: str | None = None, config_fingerprint: str | None = None,
                 recording: str | None = None):
        self.effect_attempted = effect_attempted
        self.unavailable = unavailable
        self.release_id = release_id
        self.source_revision = source_revision
        self.config_fingerprint = config_fingerprint
        self.target = target
        self.handoff_reason = handoff_reason
        # Another lifecycle operation holds the host lock; nothing was attempted.
        self.busy = busy
        # A deliberate operator state (for example de-enrolled) refused this verb.
        self.skip_reason = skip_reason
        # A stop ran, left something and said what. On record, the every-minute job runs it
        # again; without a record, keepalive starts the bot again.
        self.stop_refused, self.stop_on_record = stop_refused, stop_on_record
        # A start that was refused after it took back a stop that was waiting.
        self.stop_withdrawn = False
        # Whether the record landed of a stop or a restart that was tried and not proved.
        self.recording = recording
        super().__init__(reason)


class LeftAlone(BotLifecycleError):
    """A note stands that nothing restarts or stops this bot (leave_alone.py)."""

    def __init__(self, bot: str, note: leave_alone.Note, *, by: str, done: str):
        self.note, self.hint = note, note.way_on(bot, by)
        super().__init__(note.refusal(bot, done), skip_reason="left_alone")


class SessionStillExiting(BotLifecycleError):
    """A stopped bot's session is still exiting (#2981).

    The unit is gone and reads inactive, but its quiet check refused, and a read
    after it found ``processes`` processes still in the unit's cgroup. A bot unit
    runs KillMode=process, so systemd reads it stopped while the session it
    started (tmux, claude, MCP servers) exits, which on a loaded host can take
    longer than the stop's wait of ``settle_s`` seconds. A stop that ran has
    nothing left to do: its record stays, and ``recording`` says whether its
    record and its bot_stopped row landed. Run again once the session has gone,
    the stop proves it quiet.
    """

    def __init__(self, processes: int, *, settle_s: int, recording: str | None = None, **kwargs):
        self.processes, self.settle_s = processes, settle_s
        super().__init__(f"the stopped session is still exiting: {processes} "
                         f"{'process' if processes == 1 else 'processes'} left in its unit's cgroup",
                         unavailable=True, recording=recording, **kwargs)


class TelegramTokenMissing(BotLifecycleError):
    """A bot was started, and is known to have no Telegram token: it cannot become ready.

    ``env_file`` is the bot's own .env, where the token belongs."""

    def __init__(self, bot: str, env_file: Path, **kwargs):
        self.env_file = env_file
        super().__init__(f"{bot} has no Telegram token", effect_attempted=True, unavailable=True, **kwargs)


class BotWaitsAtFirstUse(BotLifecycleError):
    """A bot was started, and its window waits at one of Claude's first-use screens, which it does not get past by itself.

    ``seen`` is first_use.py's answer. The bot stays where it is, and the next start replaces it."""

    def __init__(self, bot: str, seen: first_use.FirstUse, bot_dir: Path, **kwargs):
        self.seen, self.bot_dir = seen, bot_dir
        super().__init__(f"{bot} {seen}", effect_attempted=True, unavailable=True, **kwargs)


class StaleHandoffError(BotLifecycleError):
    """A saved handoff the verifier read and found too old for its window (#2553).

    It carries the two ages its verdict read, in seconds: ``age_s`` from the
    capture's own last_updated, and ``mtime_age_s`` from its file's write,
    which is negative while the file's time is ahead of this host's clock.
    """

    def __init__(self, *, age_s: float, mtime_age_s: float):
        self.age_s, self.mtime_age_s = age_s, mtime_age_s
        super().__init__("self restart requires a fresh owned session handoff")


class HandoffDirectoryRefused(BotLifecycleError):
    """A directory on the way to the session's handoff is refused (#2927, #2935).

    It is redirected or not this user's own, on the way to the session's own
    handoff below data/ (data/claudna, its sessions/ and the session's own
    directory) or to .claude/session.md (the bot directory and its .claude). Or
    the walk down to the session's own directory
    (`handoff_file._directories_present`) cannot look up the next directory on
    the way: an I/O error occurs, or the directory it looks in, data/claudna or
    its sessions/, cannot be searched. The walk calls lstat on each directory,
    which needs search permission on the directory it is in, not read
    permission, so one that can be searched but not read is not refused. data/
    itself is not refused when it is redirected, not this user's or cannot be
    searched: it holds the native-session receipt that names the session, and
    that receipt then cannot be read, so no session is named. Nor is the
    session's own directory when it cannot be searched or an I/O error occurs
    inside it: its handoff reads as absent. Either way the readers read
    .claude/session.md.

    The readers refuse such a directory rather than read past it, so `bot
    handoff --check` cannot read the handoff as saved until it is repaired. It
    reads unknown (file_unverified) for one below data/, and pending or unknown
    (file_unverified) for a bot directory or .claude that is not this user's.
    A redirected bot directory or .claude is refused before that, by the read
    of the effective configuration. For a data/ it cannot search, --check
    reads unknown (request_unreadable): it reads its request there first. So
    `bot handoff`, meeting a refused directory as it verifies a save, says to
    repair it first.
    """


class HandoffRequestRefused(BotLifecycleError):
    """`bot handoff` refused before it recorded a request or sent anything (#2935).

    A directory the request needs is redirected (a link), is not a directory,
    is not this user's or cannot be searched: data/, which holds the request,
    or the bot directory or its .claude, whose file clock stamps it. The answer
    names the directory, the cause and the repair. Nothing was sent, so the
    handoff is asked again once the directory is repaired: there is no request
    for --check to read. One that fails after the request, as the save is
    verified, is HandoffDirectoryRefused.
    """

    def __init__(self, bot: str, directory: str, cause: str, repair: str):
        self.directory, self.cause, self.repair = directory, cause, repair
        super().__init__(f"{bot}'s {directory} directory {cause}, so bot handoff recorded no "
                         "request and sent nothing", unavailable=True)


# A cause _unusable_directory names, and its repair.
_DIRECTORY_REPAIRS = {
    "is redirected (a link)": "put the directory itself back in place of the link",
    "is not a directory": "put the directory itself back in its place",
    "is not this user's": "give it back to this user",
    "cannot be searched": "give this user search permission on it",
}


def _unusable_directory(path: Path) -> str | None:
    """Why `bot handoff` cannot record its request through this directory, or None (#2935).

    None also when it cannot tell: a directory that is not there, or one whose
    own entry cannot be read, leaves the refusal that met it as it was.
    """
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return "is redirected (a link)"
    if not stat.S_ISDIR(info.st_mode):
        return "is not a directory"
    if info.st_uid != os.getuid():
        return "is not this user's"
    if not os.access(path, os.X_OK):
        return "cannot be searched"
    return None


def _refuse_unusable_directory(bot: str, bot_dir: Path, names: tuple[str, ...],
                               exc: BotLifecycleError) -> None:
    """Raise HandoffRequestRefused for the first of names (below bot_dir) that is unusable.

    Called once a step before the request has refused: it names what refused
    it, and returns when none of them is unusable (#2935).
    """
    for name in names:
        cause = _unusable_directory(bot_dir / name if name != "bot" else bot_dir)
        if cause is not None:
            raise HandoffRequestRefused(bot, name, cause, _DIRECTORY_REPAIRS[cause]) from exc


@dataclass(frozen=True)
class BotLifecycleResult:
    fleet: str
    bot: str
    release_id: str | None
    target: str
    state: str
    changed: bool
    readiness: str
    handoff: str = "not_applicable"
    request_id: str | None = None
    log_path: str | None = None
    reason: str | None = None
    # A stop: whether its local record and its plane row landed; a start or a restart:
    # whether its plane row landed (#2243, #1583).
    recording: str | None = None
    # A start that could not remove the stop record (#2243): while it stays, a later
    # loss of the bot's unit reads as a deliberate stop. None when it was removed or
    # there was none.
    stop_record_kept: bool | None = None
    source_revision: str | None = None
    config_fingerprint: str | None = None
    # A stop that waits (state "stopping", bot_stop.py): what for, the program's name when
    # it is a background command, since when, and True when nothing will look again.
    waits_for: str | None = None
    waits_on: str | None = None
    stopping_since: str | None = None
    stopping_by: str | None = None
    stopping_now: bool | None = None  # asked for with --now
    stopping_begun: bool | None = None  # past taking back: under way, or cut short
    stopping_fixed: bool | None = None  # a person's, and a bot asks: it cannot change it
    nobody_looks: bool | None = None
    # A start that took back a stop still waiting: the bot keeps running.
    stop_withdrawn: bool | None = None
    # ... or that took the lead's part of a team stop back: this lead keeps running too.
    lead_kept: str | None = None
    # A sweep that left the bot out for a note (leave_alone.py): until when, by whom and why.
    left_alone: dict | None = None
    # A fresh session: what its start does with the saved handoff, as `_fresh_handoff` found it
    # before the stop (read, too_old, no_command, none, unknown), and the handoff's age (#1638).
    saved_handoff: str | None = None
    saved_handoff_age_s: int | None = None


@dataclass(frozen=True)
class BotHandoffResult:
    fleet: str
    bot: str
    release_id: str | None
    target: str
    handoff: str
    reason: str
    source_revision: str | None = None
    config_fingerprint: str | None = None


class HandoffState(NamedTuple):
    state: str  # saved, pending or unknown
    reason: str
    requested_at: str | None = None
    written_at: str | None = None


@dataclass(frozen=True)
class BotHandoffCheck:
    fleet: str
    bot: str
    release_id: str | None
    handoff: str
    reason: str
    requested_at: str | None
    written_at: str | None
    source_revision: str | None = None
    config_fingerprint: str | None = None


@dataclass(frozen=True)
class BotControlResult:
    fleet: str
    bot: str
    release_id: str | None
    target: str
    control: str
    outcome: str
    source_revision: str | None = None
    config_fingerprint: str | None = None


def _owned_handoff_dir(bot_dir: Path) -> Path:
    """The bot's .claude directory, when it and the bot directory are this user's own directories."""
    handoff_dir = bot_dir / ".claude"
    try:
        bot_info = bot_dir.lstat()
        dir_info = handoff_dir.lstat()
    except OSError as exc:
        raise BotLifecycleError("self restart requires an owned handoff directory") from exc
    if (not stat.S_ISDIR(bot_info.st_mode) or bot_info.st_uid != os.getuid()
            or not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.getuid()):
        # Refused as a redirected session directory is, so bot handoff says to repair it
        # (#2935). bot handoff meets a redirected one here only when it was redirected after
        # the request: the read of the effective configuration refuses it before that. One
        # the lstat above cannot read is not refused so: a missing one reads pending in
        # --check, and a save can still land there.
        raise HandoffDirectoryRefused("self restart requires an owned handoff directory")
    return handoff_dir


# The coarsest file clock in common use, FAT's, keeps 2 s.
_HANDOFF_CLOCK_WAIT_S = 5


def _file_clock_ns(handoff_dir: Path) -> int:
    """One reading of the clock that stamps files in handoff_dir: a new file's mtime.

    The file has no name where the filesystem takes O_TMPFILE, and is unlinked
    at once elsewhere.
    """
    with tempfile.TemporaryFile(dir=handoff_dir) as stream:
        return os.fstat(stream.fileno()).st_mtime_ns


def _handoff_clock_ns(bot_dir: Path) -> int:
    """A handoff request's time, in epoch ns, on the clock that stamps the owned handoff file (#2528).

    A file's mtime comes from the filesystem, not from time.time_ns(): the
    kernel stamps files from a clock that advances once a timer tick (it
    trailed time_ns() by up to 7.4 ms with a 4 ms tick), and a filesystem can
    keep whole seconds. So a request timed with time_ns() can postdate the
    handoff written for it. A file created in the handoff's own directory is
    stamped by the same clock, at the same granularity. Its first reading can
    equal a capture saved just before it, in the same tick, so the request
    takes the clock's next reading: every file already written there reads
    older than it, and no file written after it does.
    """
    handoff_dir = _owned_handoff_dir(bot_dir)
    try:
        first = _file_clock_ns(handoff_dir)
        deadline = time.monotonic() + _HANDOFF_CLOCK_WAIT_S
        while (stamp := _file_clock_ns(handoff_dir)) <= first:
            if time.monotonic() > deadline:
                raise OSError("the handoff directory's file clock did not move")
            time.sleep(0.001)
    except OSError as exc:
        raise BotLifecycleError("self restart requires an owned handoff directory") from exc
    return stamp


_REFRESH_BEGIN = b"<!-- claudlobby first-adoption reference refresh begin -->"
_REFRESH_END = b"<!-- claudlobby first-adoption reference refresh end -->"
_TIMESTAMP = re.compile(rb"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _refresh_envelope(bot_dir: Path, timestamp: str, *, field: str = "references_refreshed") -> bytes:
    """Fresh reference timestamp, explicitly separate from the old session capture.

    Before #2094 the field was ``last_updated``; the reader still accepts that
    shape, and the next write is always this one.
    """
    return (f"---\ncwd: {bot_dir}\n{field}: {timestamp}\nschema_version: 2\n---\n".encode()
            + _REFRESH_BEGIN + b"\n"
            + b"This timestamp marks a canonical task-reference refresh, not a new session capture.\n"
            + b"The original handoff bytes below are historical and their capture freshness is unverified.\n"
            + b"Read the canonical task and assignment IDs in the section at the end of this file.\n"
            + _REFRESH_END + b"\n\n")



def _strip_envelope(previous: bytes, bot_dir: Path, path: Path) -> bytes:
    """Split off the refresh envelope where the refresh writes it: a frontmatter
    followed at once by a line that is exactly _REFRESH_BEGIN (#2094). Both
    shapes are read, ``references_refreshed`` and the ``last_updated`` written
    before #2094. Its time is checked for shape only and never reused."""
    if not previous.startswith(b"---\n"):
        return previous
    end = previous.find(b"\n---\n", 3)
    if end < 0 or not previous.startswith(_REFRESH_BEGIN + b"\n", end + 5):
        return previous  # the session's own frontmatter
    head = previous[:end + 5]
    for field in ("references_refreshed", "last_updated"):
        found = re.search(rb"^" + field.encode() + rb": (\S+)$", head, re.M)
        if found and _TIMESTAMP.fullmatch(found.group(1)):
            envelope = _refresh_envelope(bot_dir, found.group(1).decode(), field=field)
            if previous.startswith(envelope):
                return previous[len(envelope):]
    raise ValueError(f"existing canonical reference refresh is malformed: {path}")


def _handoff_capture(bot_dir: Path, *, not_before: int | None = None,
                     path: Path | None = None) -> tuple[float, datetime]:
    """The owned handoff file's mtime and its session capture's last_updated.

    The file is the current session's own when it has one, else the bot's
    .claude/session.md (`handoff_file.resolve`, #2924), unless a caller names it.
    The session capture's own frontmatter decides. Under the activation's
    reference refresh envelope (#2094) that is the capture below it: the
    activation's own reader finds the envelope, so the two agree on it, and
    one that reader refuses is refused here by name (#2119). A directory below
    data/ on the way to the session's own file that cannot be read (an I/O
    error, or no search permission on data/claudna or its sessions/) is refused
    the same way as a redirected one, so each door gives its own refusal
    (#2927). data/ itself is not (`HandoffDirectoryRefused`, #2935).
    """
    try:
        path = handoff_file.resolve(bot_dir) if path is None else path
    except (handoff_file.HandoffFileError, OSError) as exc:
        raise HandoffDirectoryRefused("self restart requires a fresh owned session handoff") from exc
    if path == handoff_file.legacy(bot_dir):
        _owned_handoff_dir(bot_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise BotLifecycleError("self restart requires an owned handoff file")
            head = stream.read(8192)
        try:
            head = _strip_envelope(head, bot_dir, path)
        except ValueError as exc:
            raise BotLifecycleError(
                "self restart requires a fresh owned session handoff, and the reference refresh"
                " envelope at its top is malformed (the next activation refuses it too):"
                " delete that envelope block") from exc
        close = head.find(b"\n---\n", 4)
        if not head.startswith(b"---\n") or close < 0:
            raise ValueError("missing handoff frontmatter")
        # Only the frontmatter is decoded: the read can end inside a character.
        header = head[:close + 5].decode("utf-8")
        frontmatter = header[4:-5]
        if len(re.findall(r"^last_updated\s*:", frontmatter, re.MULTILINE)) != 1:
            raise ValueError("missing UTC handoff timestamp")
        fields, _ = parse_frontmatter(header)
        value = fields.get("last_updated")
        if isinstance(value, datetime):
            stamp = value
        elif isinstance(value, str):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            raise ValueError("invalid handoff timestamp")
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("naive handoff timestamp")
        if not_before is not None and (
                type(not_before) is not int or not_before < 0
                or info.st_mtime_ns < not_before
                or stamp.timestamp() < not_before // 1_000_000_000):
            raise ValueError("handoff predates its request")
    except (OSError, UnicodeError, ValueError) as exc:
        raise BotLifecycleError("self restart requires a fresh owned session handoff") from exc
    return info.st_mtime, stamp


# A handoff is fresh while at most this many seconds old, by its capture's timestamp and its file's mtime.
_HANDOFF_FRESH_S = 300


def _fresh_self_handoff(bot_dir: Path, *, observed_capture: bool = False,
                        not_before: int | None = None, max_age_s: int = _HANDOFF_FRESH_S) -> float:
    """Require a fresh owned handoff; explicit capture already witnessed its write.

    Explicit handoff uses this same capture age below the refresh envelope (#2119).
    An optional request time in epoch nanoseconds also binds the verified
    file write and the capture's second-resolution timestamp to that request.
    Take that time with `_handoff_clock_ns`, never time.time_ns() (#2528).
    Only activation passes max_age_s, its --handoff-max-age for bots that
    saved and stayed idle (#963); bot handoff and self restart keep 300 s.
    """
    mtime, stamp = _handoff_capture(bot_dir, not_before=not_before)
    age = datetime.now(timezone.utc).timestamp() - stamp.timestamp()
    mtime_age = datetime.now(timezone.utc).timestamp() - mtime
    # Explicit capture's changed checksum proves a fresh write, but resume
    # still reads last_updated. Require a recent model timestamp on both
    # paths; tolerate future clock skew observed in the live canary.
    if not (-30 <= mtime_age <= max_age_s) or age > max_age_s:
        raise StaleHandoffError(age_s=age, mtime_age_s=mtime_age) from ValueError("handoff is stale")
    return age


_FRESH_LOOK_S = 10


def _fresh_handoff(adapter, bot_dir: Path) -> tuple[str, int | None]:
    """What a fresh session of this bot will find: a word, and the saved handoff's age in seconds (#1638).

    The start's own rule answers (`fresh_handoff_verdict` in lib-common.sh), for the handoff of the session that
    ends. The start judges again once the session is up. An answer that does not come reads "unknown", and never
    holds up a restart.
    """
    try:
        said = _native(adapter, "svc_bot_fresh_handoff", bot_dir, handoff_file.resolve(bot_dir),
                       timeout=_FRESH_LOOK_S)
    except (BotLifecycleError, InventoryError, OSError, ValueError):
        return "unknown", None
    found = re.fullmatch(r"(none)|(read|too_old|no_command)\t(-?[0-9]+)", said)
    if found is None:
        return "unknown", None
    return ("none", None) if found[1] else (found[2], max(0, int(found[3])))


_HANDOFF_REQUEST = ".handoff-request"
_HANDOFF_CAPTURE_WAIT_S = 900
_HANDOFF_CAPTURE_POLL_S = 2


def _handoff_boundary(requested, native_result):
    return None if native_result == {"marker": "handoff-skipped:recent", "returncode": 0} else requested


def wait_for_handoff(bot_dir: Path, *, requested: int, native_result: dict | None,
                     target: str, max_age_s: int = _HANDOFF_FRESH_S,
                     wait_s: int = _HANDOFF_CAPTURE_WAIT_S,
                     poll_s: int = _HANDOFF_CAPTURE_POLL_S, _clock=None) -> float:
    """Verify one recorded save, observing a native timeout without another send.

    The caller persists intent before sending and owns stop/start. Only a
    successful native recent-skip permits a capture older than the request.
    A missing/unknown native result can be reconciled by a genuine late save,
    but never authorizes another native request or an inferred successful save.
    """
    boundary = _handoff_boundary(requested, native_result)
    if native_result != {"marker": "handoff-timeout", "returncode": 3}:
        return _fresh_self_handoff(bot_dir, not_before=boundary, max_age_s=max_age_s)
    clock = time if _clock is None else _clock
    started = clock.monotonic()
    deadline, next_progress = started + wait_s, started
    while True:
        try:
            age = _fresh_self_handoff(bot_dir, not_before=boundary, max_age_s=max_age_s)
        except BotLifecycleError as exc:
            now = clock.monotonic()
            if now >= deadline:
                raise BotLifecycleError(
                    f"still waiting for checkpoint from {target}: no fresh verified session handoff "
                    f"arrived within {wait_s} s; the existing handoff request is retained and is never resent",
                    unavailable=True, handoff_reason="timeout") from exc
            if now >= next_progress:
                print(f"waiting for checkpoint from {target} ({now - started:.0f} s elapsed); "
                      "observing the existing request", file=sys.stderr, flush=True)
                next_progress = now + 30
            clock.sleep(min(poll_s, deadline - now))
        else:
            print(f"checkpoint verified for {target}; continuing", file=sys.stderr, flush=True)
            return age


def _write_handoff_request(bot_dir: Path, value: dict) -> bool:
    """Atomically retain request intent/result in the existing owned metadata file."""
    data = bot_dir / "data"
    try:
        data.mkdir(mode=0o700, exist_ok=True)
        info = data.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        fd, tmp = tempfile.mkstemp(dir=data, prefix=_HANDOFF_REQUEST + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(value) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, data / _HANDOFF_REQUEST)
            directory_fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
    except OSError:
        return False
    return True


def _read_handoff_request(bot_dir: Path) -> dict | None:
    """Read the shared save intent without following a redirected metadata file."""
    path = bot_dir / "data" / _HANDOFF_REQUEST
    try:
        data = path.parent.lstat()
        if not stat.S_ISDIR(data.st_mode) or data.st_uid != os.getuid():
            raise OSError("not an owned request directory")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise OSError("not an owned request file")
            record = json.load(stream)
        if not isinstance(record, dict):
            raise ValueError("invalid handoff request")
    except FileNotFoundError:
        record = None
    except (OSError, ValueError) as exc:
        raise BotLifecycleError("existing handoff request cannot be verified; inspect before another save",
                                unavailable=True) from exc
    return record


def _new_handoff_request(bot_dir: Path, **fields) -> dict:
    requested = _handoff_clock_ns(bot_dir)
    record = {"request_id": str(uuid4()),
              "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(requested // 1_000_000_000)),
              "requested_ns": requested, "native_result": None, **fields}
    if not _write_handoff_request(bot_dir, record):
        raise BotLifecycleError("cannot record handoff intent; no handoff was sent", unavailable=True)
    return record


_HANDOFF_STDERR_LINES = 20


def _say_handoff_stderr(bot: str, stderr: str | None) -> None:
    """Bound worker diagnostics. A closed stderr must never prevent recording the result."""
    lines = [line for line in (stderr or "").splitlines() if line.strip()]
    said = [f"bot handoff {bot}: {line}" for line in lines[:_HANDOFF_STDERR_LINES]]
    if len(lines) > _HANDOFF_STDERR_LINES:
        said.append(f"bot handoff {bot}: {len(lines) - _HANDOFF_STDERR_LINES} more lines of the handoff "
                    "worker's stderr not shown")
    if sys.stderr is None:  # Closed when Python started: print would write to stdout.
        return
    try:
        for line in said:
            print(line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed or broken stderr: the lines are lost, and nothing else.


@dataclass(frozen=True)
class _HandoffOutcome:
    marker: str
    returncode: int = 0
    stderr: str = ""


def _explicit_handoff(root: Path, spec, adapter: Adapter, command: str, account: Path,
                      selected=None) -> _HandoffOutcome:
    """Ask once. A changed file ends the wait, then the caller verifies the request-bound capture."""
    from .standalone import session_command
    from .standalone.supervisor_socket import private_server

    bot_dir = spec.bot_dir
    tmpdir = spec.environment["TMUX_TMPDIR"]
    label, configured = private_server(bot_dir)
    unavailable = _HandoffOutcome("handoff-unavailable", 3)
    if (not bot_dir.is_absolute() or not Path(tmpdir).is_absolute() or any(c in tmpdir for c in "\n\t")
            or not label or label != spec.label or configured and configured != tmpdir):
        return unavailable
    deadline = time.monotonic() + 45
    try:
        watched = handoff_file.watch(bot_dir)
        before, written = handoff_file.snapshot(bot_dir, watched)
        if time.time() - written < _HANDOFF_FRESH_S:
            with suppress(BotLifecycleError):
                _fresh_self_handoff(bot_dir)
                return _HandoffOutcome("handoff-skipped:recent")
        status = session_command.status(
            command, account, bot_dir,
            flags=" ".join(selected.extra_flags) if selected else "",
            plugin_dirs=selected.env.get("CLAUDE_CODE_PLUGIN_DIRS", "") if selected else "",
        )
        if status not in {"available", "unverifiable"}:
            return _HandoffOutcome("handoff-skipped:capability", 0,
                                   f"HANDOFF SKIP — no session-handoff capability [{status}]")
        tmux = adapter._tmux()
        if not tmux:
            return unavailable
        worker = Path(__file__).with_name("standalone") / "pane_send.py"
        done = adapter._invoke([sys.executable, "-I", "-S", "-X", "utf8", str(worker), "handoff",
                                str(root), label, bot_dir.name, tmux], deadline - time.monotonic(),
                               tmux_tmpdir=tmpdir, input=command.encode(), text=False)
        detail = done.stderr.decode(errors="replace")
        if not done.returncode and done.stdout == b"no-session\n":
            return _HandoffOutcome("handoff-skipped:no-session", 0, detail)
        if done.returncode or done.stdout != b"submitted\n":
            return _HandoffOutcome("handoff-unavailable", 3, detail)
        end = time.monotonic() + 30
        while time.monotonic() < min(end, deadline):
            after, written = handoff_file.snapshot(bot_dir, watched)
            if time.time() - written < 60 and after != before:
                return _HandoffOutcome("handoff-saved", 0, detail)
            time.sleep(1)
        return _HandoffOutcome("handoff-timeout" if end <= deadline else "handoff-unavailable", 3, detail)
    except (handoff_file.HandoffFileError, OSError) as exc:
        return _HandoffOutcome("handoff-unavailable", 3, str(exc))


def _record_native_handoff(bot_dir: Path, record: dict, outcome: _HandoffOutcome) -> str:
    record["native_result"] = {"marker": outcome.marker or "unrecognized", "returncode": outcome.returncode}
    if not _write_handoff_request(bot_dir, record):
        raise BotLifecycleError("cannot record handoff result; existing request is retained",
                                unavailable=True)
    return outcome.marker


def save_planned_checkpoint(bot_dir: Path, label: str, tmpdir: str, adapter: Adapter, *,
                            operation_id: str, context=None, on_busy=None, give_way=None) -> dict:
    """Observe exact durable native continuation; never ask the model to save.

    While the native session is busy it waits, and says so on stderr every 30 s.
    A stderr that cannot take that line, closed or broken, loses it and stops
    nothing (#2935). bot restart's planned checkpoint and a host update's
    checkpoint both wait here. Only the first busy observation calls on_busy,
    with the clocks and limit of this wait, excluding account resolution.
    ``give_way`` is asked at each look, and raises to end the wait.
    """
    from .native_session import checkpoint, checkpoint_account, NativeSessionBusy, NativeSessionError
    if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", operation_id):
        raise BotLifecycleError("checkpoint requires one exact operation ID")
    try:
        account = (checkpoint_account(bot_dir, label, adapter) if context is None
                   else checkpoint_account(bot_dir, label, adapter, context=context))
    except (NativeSessionError, OSError, InventoryError, subprocess.SubprocessError) as exc:
        raise BotLifecycleError(str(exc), unavailable=True) from exc
    started_at, started = int(time.time()), time.monotonic()
    deadline, next_progress = started + _HANDOFF_CAPTURE_WAIT_S, started
    while True:
        try:
            return checkpoint(bot_dir, label, tmpdir, adapter, operation_id=operation_id, account=account)
        except NativeSessionBusy as exc:
            if give_way is not None:
                give_way()
            now = time.monotonic()
            if now >= deadline:
                raise BotLifecycleError("still waiting for native idle; original update is retained and no model request was sent",
                                        unavailable=True, handoff_reason="timeout") from exc
            if on_busy is not None:
                on_busy(started_at, started, _HANDOFF_CAPTURE_WAIT_S)
                on_busy = None
                now = time.monotonic()
            if now >= next_progress:
                if sys.stderr is not None:  # Closed when Python started: print would write to stdout.
                    try:
                        print(f"waiting for native idle from {label} ({now - started:.0f} s elapsed); "
                              "no model request", file=sys.stderr, flush=True)
                    except (OSError, ValueError):
                        # A closed or broken stderr: the line is lost, and the wait goes on. Raised
                        # here, in the busy session's handler, it would leave the wait raw: the
                        # handler for an OSError beside it never takes it.
                        pass
                next_progress = now + 30
            time.sleep(max(0, min(_HANDOFF_CAPTURE_POLL_S, deadline - now)))
        except (NativeSessionError, OSError, InventoryError, subprocess.SubprocessError) as exc:
            raise BotLifecycleError(str(exc), unavailable=True) from exc


def _checkpoint_image(bot_dir: Path) -> dict:
    """Hash only the owned capture, refusing replacement or concurrent writes."""
    try:
        path = _owned_handoff_dir(bot_dir) / "session.md"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
                raise OSError("not an owned capture")
            digest = hashlib.sha256(stream.read()).hexdigest()
            after = os.fstat(stream.fileno())
        current = path.lstat()
        identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if identity(before) != identity(after) or identity(after) != identity(current):
            raise OSError("capture changed while reading")
    except OSError as exc:
        raise BotLifecycleError("checkpoint capture cannot be verified", unavailable=True) from exc
    return {"capture_sha256": digest, "capture_mtime_ns": after.st_mtime_ns}


def _checkpoint_request(bot_dir: Path, proof: dict, *, absent_ok=False) -> dict | None:
    fields = {"schema", "operation_id", "request_id", "requested_ns", "bot_dir", "label", "native_result",
              "last_updated", "capture_sha256", "capture_mtime_ns"}
    if (not isinstance(proof, dict) or set(proof) != fields or type(proof["schema"]) is not int
            or proof["schema"] != 1 or proof["bot_dir"] != str(bot_dir)
            or type(proof["requested_ns"]) is not int or proof["requested_ns"] < 0
            or type(proof["capture_mtime_ns"]) is not int or proof["capture_mtime_ns"] < 0
            or not isinstance(proof["capture_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", proof["capture_sha256"])):
        raise BotLifecycleError("checkpoint request proof is invalid", unavailable=True)
    record = _read_handoff_request(bot_dir)
    if record is None and absent_ok:
        return None
    if (record is None or record.get("checkpoint_proof") != proof
            or any(record.get(key) != proof[key] for key in
                   ("operation_id", "request_id", "requested_ns", "native_result"))
            or record.get("checkpoint_label") != proof["label"]):
        raise BotLifecycleError("checkpoint request differs from its recorded proof", unavailable=True)
    return record


def verify_checkpoint_after_stop(bot_dir: Path, proof: dict) -> None:
    """Require unchanged request/capture after caller-proven quiet, without an age cliff.

    This is a file verifier, not evidence that a native consumer stopped or
    did no later work. The caller must retain its quiet/no-new-work fence.
    """
    if proof.get("kind") == "native-session-v1":
        from .native_session import verify
        verify(bot_dir, proof)
        return
    _checkpoint_request(bot_dir, proof)
    image = _checkpoint_image(bot_dir)
    # A proof from before native sessions hashed .claude/session.md, so it is read there (#2924).
    _, stamp = _handoff_capture(bot_dir, not_before=_handoff_boundary(proof["requested_ns"], proof["native_result"]),
                                path=handoff_file.legacy(bot_dir))
    if (image != {key: proof[key] for key in ("capture_sha256", "capture_mtime_ns")}
            or stamp.isoformat() != proof["last_updated"] or _checkpoint_image(bot_dir) != image):
        raise BotLifecycleError("checkpoint capture differs from its saved proof", unavailable=True)


def retire_planned_checkpoint(bot_dir: Path, proof: dict) -> None:
    """Under the caller's lifecycle lock, retire only this operation's request."""
    if proof.get("kind") == "native-session-v1":
        from .native_session import confirm
        confirm(bot_dir, expected=proof["session"])
        return
    if _checkpoint_request(bot_dir, proof, absent_ok=True) is not None:
        (bot_dir / "data" / _HANDOFF_REQUEST).unlink()
        directory_fd = os.open(bot_dir / "data", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _planned_restart_handoff(bot_dir: Path, label: str, tmpdir: str,
                             adapter: Adapter, give_way=None) -> dict:
    proof = save_planned_checkpoint(bot_dir, label, tmpdir, adapter, operation_id="restart:" + label,
                                    give_way=give_way)
    # The native-session owner retains the exact transcript prefix through
    # launch; a matching process-bound SessionStart completes continuation.
    return proof


def handoff_state(bot_dir: Path) -> HandoffState:
    """What came of the door's last recorded handoff request, from files only (#990).

    The handoff file is the current session's own when it has one, else
    .claude/session.md (`handoff_file.resolve`, #2924), so a request the
    per-directory reader left pending reads saved once the session saved its own.
    saved: the handoff file was written after the request, and its capture's
    own last_updated is no older than the request less the 300 s
    `_fresh_self_handoff` allows a model's timestamp, so a rewrite with no new
    capture (activation's reference refresh) is not one. pending: not written
    since the request; the bot may still be writing it, or may never, since a
    turn can end without writing it (#963). unknown: no request is recorded,
    or the file cannot be verified.
    """
    try:
        record = json.loads((bot_dir / "data" / _HANDOFF_REQUEST).read_text(encoding="utf-8"))
        requested_at = record["requested_at"]
        requested = datetime.strptime(requested_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
        requested_ns = record.get("requested_ns")
        if requested_ns is not None and (type(requested_ns) is not int or requested_ns < 0):
            raise ValueError("invalid request boundary")
    except FileNotFoundError:
        return HandoffState("unknown", "no_request_recorded")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return HandoffState("unknown", "request_unreadable")
    pending = HandoffState("pending", "not_written_since_request", requested_at)
    try:
        path = handoff_file.resolve(bot_dir)
        info = path.lstat()
    except FileNotFoundError:
        return pending
    except (OSError, handoff_file.HandoffFileError):
        return HandoffState("unknown", "file_unverified", requested_at)
    if stat.S_ISREG(info.st_mode) and (info.st_mtime_ns < requested_ns if requested_ns is not None
                                      else info.st_mtime < requested):
        return pending
    try:
        mtime, stamp = _handoff_capture(bot_dir, path=path)
    except BotLifecycleError:
        return HandoffState("unknown", "file_unverified", requested_at)
    if mtime < requested:
        return pending
    written_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime))
    if stamp.timestamp() < (requested_ns // 1_000_000_000 if requested_ns is not None else requested - 300):
        return HandoffState("unknown", "capture_predates_request", requested_at, written_at)
    return HandoffState("saved", "written_after_request", requested_at, written_at)


def _self_restart_log(bot_dir: Path) -> tuple[int, Path]:
    log_dir = bot_dir / "logs"
    try:
        info = log_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("unowned log directory")
        path = log_dir / "startup.log"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            raise OSError("unowned startup log")
        return fd, path
    except OSError as exc:
        raise BotLifecycleError("self restart outcome log is unavailable") from exc


def _log_self_result(fd: int, request_id: str, *, status: str, **fields: object) -> None:
    row = {"event": "self_restart", "request_id": request_id, "status": status,
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}
    os.write(fd, (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode())


def _schedule_self_restart(*, root: Path, fleet: str, bot: str,
                           ceiling: int | None, bot_dir: Path,
                           fresh: bool = False) -> BotLifecycleResult:
    if fresh:
        # The new session has only this handoff to resume from (#2696).
        _fresh_self_handoff(bot_dir)
    saved, saved_age = _fresh_handoff(Adapter(None), bot_dir) if fresh else (None, None)
    with mutation_admission(root, identity=RuntimeIdentity.current(),
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as current:
        provenance = (_release_id(current), _provenance(current))
    log_fd, log_path = _self_restart_log(bot_dir)
    request_id = str(uuid4())
    admitted_read, admitted_write = os.pipe()
    release_read, release_write = os.pipe()
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        pid = os.fork()
    except OSError as exc:
        for fd in (log_fd, admitted_read, admitted_write, release_read, release_write):
            os.close(fd)
        raise BotLifecycleError("self restart could not launch its completion witness") from exc
    if pid == 0:
        os.close(admitted_read)
        os.close(release_write)
        admitted = False
        try:
            os.setsid()  # macOS has no setsid utility; leave the dying tmux group.
            null_fd = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null_fd, 0)
            os.close(null_fd)
            os.dup2(log_fd, 1)
            os.dup2(log_fd, 2)

            def after_lock() -> None:
                nonlocal admitted
                os.write(admitted_write, b"1")
                admitted = True
                os.close(admitted_write)
                # The caller flushes its requested result before exiting.
                # Keep both admission locks held while awaiting that exit.
                ready, _, _ = select.select([release_read], [], [], _SELF_RESPONSE_WAIT_S)
                if not ready or os.read(release_read, 1) != b"":
                    raise BotLifecycleError("requesting CLI did not finish its response")

            result = set_bot_running(root=root, fleet=fleet, bot=bot, running=True,
                                     restart=True, ceiling=ceiling, fresh=fresh, _self_child=True,
                                     _on_lock=after_lock, _expected_provenance=provenance)
            _log_self_result(log_fd, request_id, status="complete",
                             release_id=result.release_id, source_revision=result.source_revision,
                             config_fingerprint=result.config_fingerprint, target=result.target,
                             readiness=result.readiness, handoff=result.handoff, recording=result.recording)
            os._exit(0)
        except BaseException as exc:
            if not admitted:
                try:  # a held lock's own words, which name the holder; else a bare no
                    os.write(admitted_write, str(exc).encode() if getattr(exc, "busy", False) else b"0")
                except OSError:
                    pass
            try:
                fields = {"error": type(exc).__name__}
                if isinstance(exc, BotLifecycleError):
                    fields["effect_attempted"] = exc.effect_attempted
                    fields["reason"] = str(exc)
                    if exc.recording is not None:
                        fields["recording"] = exc.recording
                _log_self_result(log_fd, request_id, status="incomplete", **fields)
            except OSError:
                pass
            os._exit(1)
    os.close(admitted_write)
    os.close(release_read)
    os.close(log_fd)
    ready, _, _ = select.select([admitted_read], [], [], 5)
    admitted = os.read(admitted_read, 1024) if ready else b""
    os.close(admitted_read)
    if admitted != b"1":
        os.close(release_write)
        if not ready:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if len(admitted) > 1:
            raise BotLifecycleError(admitted.decode("utf-8", "replace"), busy=True)
        raise BotLifecycleError("self restart completion witness was not admitted")

    def release_after_response() -> None:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os.close(release_write)

    atexit.register(release_after_response)
    return _bot_result(BotLifecycleResult, current, fleet, bot, _release_id(current), "",
                              "requested", False, "not_checked",
                              "fresh_session" if fresh else "native_session",
                              request_id, str(log_path), saved_handoff=saved, saved_handoff_age_s=saved_age)


@contextmanager
def _operation_lock(root: Path, operation: str, fleet: str | None = None, bot: str | None = None):
    """Serialize selected bot operations after host mutation admission. The lock's file
    says who holds it, so that the refusal of another command can name them (#2228)."""
    path = root / "state/bot-lifecycle.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        linked = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or (info.st_dev, info.st_ino) != (linked.st_dev, linked.st_ino)):
            raise BotLifecycleError("bot lifecycle lock is not private or changed")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise BotLifecycleError("only this account may change the file state/bot-lifecycle.lock; "
                                    "run chmod 600 on it, then try again")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)  # a copy or a restore opened it
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            holder = os.pread(fd, 512, 0).decode("utf-8", "replace")
            raise BotLifecycleError("another bot lifecycle operation is running on this host"
                                    + (f": {holder}" if holder else ""), busy=True) from exc
        fleet = fleet or os.environ.get("FLEET_NAME")
        whose = f" of {fleet}/{bot}" if fleet and bot else f" of {bot}" if bot else ""
        with suppress(OSError):  # a full disk costs the name, never the operation
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{operation}{whose}, since {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}, "
                          f"process {os.getpid()}".encode(errors="replace"), 0)
        try:
            yield
        finally:
            with suppress(OSError):
                os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def refuse_while_changed(root: Path, operation: str, fleet: str, bot: str) -> None:
    """Refuse while another command is at work on this very bot. The lock's file names whom it holds; a command
    that was killed leaves its name there, but not the lock."""
    try:
        named = f" of {fleet}/{bot}, " in (root / "state/bot-lifecycle.lock").read_text(errors="replace")
    except OSError:
        return
    if named:
        with _operation_lock(root, operation, fleet, bot):
            pass


def _release_id(current):
    return None


def _provenance(current):
    return {"source_revision": current.revision, "config_fingerprint": current.config_fingerprint}


def _bot_result(result_type, current, *args, **kwargs):
    return result_type(*args, **kwargs, **_provenance(current))


@dataclass(frozen=True)
class _CurrentBotBinding:
    adapter: object
    manager: str
    declaration: object
    entry: dict
    declarations: tuple
    spec: object
    configuration: dict

    def verify_configuration(self, *, max_bytes=None):
        path = self.spec.bot_dir / "bot.conf"
        if self.configuration.get("kind") != "file":
            raise BotLifecycleError("generated bot.conf differs from selected frozen configuration")
        if max_bytes is None:
            actual = path_state(path)["node"]
        else:
            info, content = read_bounded_regular(path, max_bytes)
            actual = {"kind": "file", "mode": stat.S_IMODE(info.st_mode),
                      "sha256": hashlib.sha256(content).hexdigest()}
        if actual != self.configuration:
            raise BotLifecycleError("generated bot.conf differs from selected frozen configuration")
        if max_bytes is not None:
            return content


def _current_bot_binding(root, current, destination, bot, adapter=None):
    """Bind one committed bot to the same exact native lifecycle owner."""
    package = destination.paths.package
    adapter = adapter or Adapter(package)
    if not isinstance(current, GitCurrentRuntime):
        raise BotLifecycleError("bot lifecycle requires a managed Git current runtime")
    from .active_config import read_current_config
    if (package.installation != current.installation or package.source_revision != current.revision
            or adapter.package.installation != current.installation
            or adapter.package.native != current.installation.native):
        raise BotLifecycleError("bot native adapter differs from current Git installation")
    snapshot = read_current_config(root, installation=current.installation, revision=current.revision)
    if snapshot != current.snapshot:
        raise BotLifecycleError("committed bot configuration changed before operation")
    catalog = _catalog(adapter.catalog())
    return _bind_committed_target(root, snapshot, destination, bot, adapter, catalog)


def _bind_committed_target(root, snapshot, destination, bot, adapter, catalog, declarations=None,
                           *, max_unit_bytes=None):
    """Bind an exact bot using an already validated snapshot and native catalog."""
    manager, domain, directories, _, _ = catalog
    placement = snapshot.get("supervision")
    if placement is not None and placement["manager"] != manager:
        raise BotLifecycleError("committed native manager differs from this host")
    if declarations is None:
        declarations = current_git_declarations(snapshot, manager)
    matches = [item for item in snapshot["units"] if item["platform"] == manager
               and item["scope"] == "bot" and item["fleet"] == destination.fleet.name
               and item["bot"] == bot and item["enroll"]]
    if len(matches) != 1:
        raise BotLifecycleError("selected bot has no unique declared native unit")
    item = matches[0]
    declaration = next((value for value in declarations if str(value.source) == item["source"]), None)
    if declaration is None:
        raise BotLifecycleError("selected bot native unit is unavailable")
    if placement is not None:
        selected_domain = placement["domain"]
        if manager == "Darwin":
            if selected_domain not in {f"gui/{os.getuid()}", f"user/{os.getuid()}"}:
                raise BotLifecycleError("committed native domain belongs to another user")
            target = f"{selected_domain}/{declaration.source.stem}"
            if selected_domain == f"gui/{os.getuid()}" and domain == f"user/{os.getuid()}":
                if not hasattr(adapter, "in_selected_gui"):
                    raise BotLifecycleError("selected GUI native adapter is unavailable", unavailable=True)
                adapter = adapter.in_selected_gui(target)
                actual_manager, domain, directories, _, _ = _catalog(adapter.catalog())
                if actual_manager != manager:
                    raise BotLifecycleError("selected native manager changed")
        if domain != selected_domain:
            raise BotLifecycleError("native adapter domain differs from committed supervision; "
                                    "invoke from the recorded domain", unavailable=True)
    if placement is not None:
        installed = Path(placement["directory"]) / declaration.source.name
    else:
        # Prototype snapshots have no placement authority after de-enrollment.
        # Exact installed evidence can still support existing-session reads.
        inventory = collect_enrollment(root, declarations, adapter=adapter,
                                       only_names=frozenset({declaration.source.name}),
                                       stop_recorded=_stop_recorded,
                                       max_unit_bytes=max_unit_bytes).require_complete()
        units = [unit for unit in inventory.units if unit.declaration.source == declaration.source]
        if len(units) != 1 or len(units[0].installed) != 1:
            raise BotLifecycleError("current bot native placement is unavailable; explicit enrollment is required")
        installed = Path(units[0].installed[0].path)
    entry = {"source": str(declaration.source), "installed": str(installed),
             "target": _target(manager, domain, declaration.source)}
    if (installed.parent not in directories or installed.parent.resolve() != installed.parent
            or installed == declaration.source or installed.is_symlink()):
        raise BotLifecycleError("selected bot native placement is redirected or ambiguous")
    spec = build_supervision_spec(destination.fleet.bots[bot], destination.fleet, destination.paths)
    states = [output["state"] for output in snapshot["owned_outputs"]
              if output["target"] == str(spec.bot_dir / "bot.conf")]
    native_label = (entry["target"].removesuffix(".service") if manager == "Linux"
                    else entry["target"].split("/")[-1])
    if (spec.bot_dir != declaration.working_directory or spec.label != declaration.source.stem
            or spec.label != native_label):
        raise BotLifecycleError("bot supervision spec differs from frozen native unit")
    if len(states) != 1:
        raise BotLifecycleError("bot has no unique committed bot.conf")
    return _CurrentBotBinding(adapter, manager, declaration, entry, declarations, spec, states[0])


def _stop_recorded(bot_dir):
    """The doors' stop check for the inventory: a recorded stop's session still
    exiting is temporary (#2981). The inventory cannot read the record itself (see
    collect_enrollment)."""
    # The record's presence is enough, even when its contents are unreadable.
    try:
        record_path(bot_dir).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _observed(root, declarations, adapter, target, installed):
    # Only reads, so a service that changes state during one is read again (#3646).
    inventory = read_settled(lambda: collect_enrollment(
        root, declarations, adapter=adapter, only_names=frozenset({installed.name}),
        stop_recorded=_stop_recorded).require_complete(), settle_s=_STOP_SETTLE_S)
    matches = [unit for unit in inventory.units if unit.target == target]
    if len(matches) != 1:
        raise BotLifecycleError("bot has no unique native inventory observation")
    unit = matches[0]
    if len(unit.installed) > 1 or unit.installed and unit.installed[0].path != str(installed):
        raise BotLifecycleError("bot has another installed native definition")
    return unit


def _bot_effect(operation, function, *args, timeout=30):
    try:
        result = operation(*args, timeout=timeout)
    except InventoryError as exc:
        raise BotLifecycleError(f"{function} refused before a native effect (rc 3)",
                                unavailable=True) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        # A lost response cannot authorize clearing the stop record.
        raise BotLifecycleError(f"{function} native observation is unavailable",
                                effect_attempted=True, unavailable=True) from exc
    if result.returncode:
        detail = "failed after beginning a native effect" if result.attempted else "refused before a native effect"
        raise BotLifecycleError(result.refusal or f"{function} {detail} (rc {result.returncode})",
                                effect_attempted=result.attempted, unavailable=True,
                                stop_refused=bool(result.refusal))


def _session_state(adapter: Adapter, spec, installed=None, target=None) -> str:
    try:
        return adapter.session_state(spec.bot_dir, spec.label, spec.environment["TMUX_TMPDIR"], installed, target)
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        raise BotLifecycleError("private bot session observation is unavailable", unavailable=True) from exc


def _native(adapter, function, *args, timeout=30):
    try:
        result = adapter.call(function, *args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BotLifecycleError(f"{function} native observation is unavailable", unavailable=True) from exc
    if result.returncode:
        raise BotLifecycleError(f"{function} refused before a native effect (rc {result.returncode})",
                                unavailable=True)
    return result.stdout.strip()


def handoff_bot(*, root: Path, fleet: str | None, bot: str,
                identity: RuntimeIdentity | None = None,
                adapter: Adapter | None = None) -> BotHandoffResult:
    """Ask the selected private session to save context; leave it running."""
    if not isinstance(bot, str) or not bot or Path(bot).name != bot or bot in {".", ".."}:
        raise BotLifecycleError("supply one exact bot ID")
    identity = identity or RuntimeIdentity.current()
    with mutation_admission(root, identity=identity,
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        with _operation_lock(root, "bot handoff", fleet, bot):
            destination, origin = resolve_operation_scope(root=root, fleet=fleet)
            if origin is not None and (origin.fleet.name != destination.fleet.name
                                       or origin.bot_id == bot
                                       or origin.bot_id != destination.fleet.manager):
                raise BotLifecycleError("only the selected fleet manager may hand off another bot")
            if bot not in destination.fleet.bots:
                raise BotLifecycleError("bot is not declared in the selected active fleet")
            selected = destination.fleet.bots[bot]
            if selected.agent_cli != "claude":
                raise BotLifecycleError("explicit handoff is unavailable for this agent CLI", unavailable=True)
            from .composer import account_settings_path
            from .standalone.session_command import HANDOFF
            account = account_settings_path(selected, destination.fleet, destination.paths).parent
            command = selected.env.get("SESSION_HANDOFF_COMMAND", os.environ.get("SESSION_HANDOFF_COMMAND", HANDOFF))
            binding = _current_bot_binding(root, release, destination, bot, adapter)
            adapter, manager = binding.adapter, binding.manager
            declaration, entry, declarations, spec = (binding.declaration, binding.entry,
                                                       binding.declarations, binding.spec)
            binding.verify_configuration()
            unit = _observed(root, declarations, adapter, entry["target"], Path(entry["installed"]))
            if not unit.installed:
                raise BotLifecycleError("bot is not enrolled in its selected native unit")
            session = _session_state(adapter, spec, entry["installed"], entry["target"])
            if session == "absent":
                return _bot_result(BotHandoffResult, release, destination.fleet.name, bot, _release_id(release),
                                        entry["target"], "skipped", "no_session")
            if session != "ready":
                raise BotLifecycleError("private bot session is unverified", unavailable=True)
            _refuse_while_stopping(root, spec.bot_dir, bot)
            try:
                prior_request = _read_handoff_request(spec.bot_dir)
            except BotLifecycleError as exc:
                # #2935: a data/ that is redirected, not this user's or cannot be searched
                # is named, with its repair; nothing has been recorded or sent.
                _refuse_unusable_directory(bot, spec.bot_dir, ("data",), exc)
                raise
            if (prior_request is not None and (prior_request.get("operation_id") is not None
                                              or handoff_state(spec.bot_dir).state != "saved")):
                raise BotLifecycleError("existing handoff request is unresolved; inspect with --check; "
                                        "it is never automatically resent, and it resolves once the "
                                        "bot's session saves a handoff", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"], handoff_reason="pending")
            try:
                request = _new_handoff_request(spec.bot_dir)
            except BotLifecycleError as exc:
                # #2935: so is a bot directory or .claude that is not this user's, whose
                # file clock the request is stamped by (item 3 of #2935, before the request).
                _refuse_unusable_directory(bot, spec.bot_dir, ("bot", ".claude"), exc)
                raise BotLifecycleError(str(exc), unavailable=True) from exc
            try:
                outcome = _explicit_handoff(root, spec, adapter, command, account, selected)
            except (OSError, subprocess.SubprocessError) as exc:
                raise BotLifecycleError("bot handoff outcome is unavailable", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"]) from exc
            _say_handoff_stderr(bot, outcome.stderr)
            marker = _record_native_handoff(spec.bot_dir, request, outcome)
            skipped = ("handoff-skipped:recent", "handoff-skipped:capability", "handoff-skipped:no-session")
            if marker == "handoff-timeout":
                raise BotLifecycleError("bot handoff timed out after 30 seconds", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"], handoff_reason="timeout")
            if outcome.returncode or marker not in ("handoff-saved", *skipped):
                raise BotLifecycleError("bot handoff outcome is unavailable", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"])
            if marker == "handoff-saved":
                try:
                    wait_for_handoff(spec.bot_dir, requested=request["requested_ns"],
                                     native_result=request["native_result"], target=entry["target"])
                except BotLifecycleError as exc:
                    # A refused handoff directory keeps its type: the answer says to repair it (#2927).
                    refusal = (HandoffDirectoryRefused if isinstance(exc, HandoffDirectoryRefused)
                               else BotLifecycleError)
                    raise refusal("fresh bot handoff file is unverified", effect_attempted=True,
                                  unavailable=True, release_id=_release_id(release), **_provenance(release),
                                  target=entry["target"]) from exc
                return _bot_result(BotHandoffResult, release, destination.fleet.name, bot, _release_id(release),
                                        entry["target"], "saved", "fresh_file_verified")
            # A definitive no-send result is not an outstanding request.
            (spec.bot_dir / "data" / _HANDOFF_REQUEST).unlink()
            return _bot_result(BotHandoffResult, release, destination.fleet.name, bot, _release_id(release),
                                    entry["target"], "skipped", marker.split(":", 1)[1])


def check_handoff(*, root: Path, fleet: str | None, bot: str) -> BotHandoffCheck:
    """Read the door's last handoff request against the handoff file (#990).

    It sends nothing and takes neither mutation admission nor the lifecycle
    lock, so it answers while another bot operation runs.
    """
    if not isinstance(bot, str) or not bot or Path(bot).name != bot or bot in {".", ".."}:
        raise BotLifecycleError("supply one exact bot ID")
    destination, origin = resolve_operation_scope(root=root, fleet=fleet)
    if origin is not None and (origin.fleet.name != destination.fleet.name
                               or origin.bot_id == bot
                               or origin.bot_id != destination.fleet.manager):
        raise BotLifecycleError("only the selected fleet manager may check another bot's handoff")
    if bot not in destination.fleet.bots:
        raise BotLifecycleError("bot is not declared in the selected active fleet")
    package = destination.paths.package
    if package.installation is None:
        raise BotLifecycleError("handoff inspection requires a managed Git installation")
    from .active_config import read_current_config
    snapshot = read_current_config(root, installation=package.installation, revision=package.source_revision)
    return BotHandoffCheck(destination.fleet.name, bot, None,
                           *handoff_state(destination.paths.bot_runtime(bot)),
                           source_revision=snapshot["revision"], config_fingerprint=snapshot["fingerprint"])


def _request_own_compaction(root: Path, identity, destination, origin, bot: str, *,
                            request_id: str | None, cancel: bool, carry_on: bool) -> CompactRequestResult:
    """#1053: a bot's `compact` on itself records a request in its own data/ and
    types nothing, since its own turn is running while it runs this CLI. It
    takes no lifecycle lock: it touches no unit and no session."""
    if origin.fleet.name != destination.fleet.name or bot not in destination.fleet.bots:
        raise BotLifecycleError("self compaction target differs from generated origin")
    if request_id is None:
        raise BotLifecycleError("a request for your own compaction needs --request-id UUID")
    if not cancel:
        heed_note(destination.paths.bot_runtime(bot), bot, by=f"bot:{origin.fleet.name}/{bot}", done="compacted")
    from .transcript_usage import current_context

    with mutation_admission(root, identity=identity,
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        try:
            outcome, request, recording = record_own_compaction(
                root, fleet=destination.fleet.name, bot=bot,
                bot_dir=destination.paths.bot_runtime(bot), request_id=request_id, cancel=cancel,
                carry_on=carry_on, context=lambda: current_context(destination.paths, destination.fleet, bot))
        except CompactRequestError as exc:
            raise BotLifecycleError(str(exc)) from exc
        return _bot_result(CompactRequestResult, release, destination.fleet.name, bot,
                           _release_id(release), "compact", outcome, request, recording)


def _submit_control(root, spec, adapter, control):
    """Recheck the selected binding immediately before invoking the bounded pane worker."""
    if control not in {"interrupt", "compact"}:
        return False
    tmpdir = spec.environment["TMUX_TMPDIR"]
    observed = _session_state(adapter, spec)
    tmux = adapter._tmux()
    if observed != "ready" or not tmux:
        return False
    worker = Path(__file__).with_name("standalone") / "pane_send.py"
    done = adapter._invoke([sys.executable, "-I", "-S", "-X", "utf8", str(worker), "control", str(root),
                            spec.label, spec.bot_dir.name, tmux, control], 45, tmux_tmpdir=tmpdir)
    return done.returncode == 0 and done.stdout.strip() == "control-submitted"


def control_bot(*, root: Path, fleet: str | None, bot: str, control: str,
                identity: RuntimeIdentity | None = None,
                adapter: Adapter | None = None, request_id: str | None = None,
                cancel: bool = False, carry_on: bool = False) -> BotControlResult | CompactRequestResult:
    """Submit one explicit control to an exact selected private session, or, for a
    bot's `compact` on itself, record its request and type nothing (#1053)."""
    if control not in {"interrupt", "compact"}:
        raise BotLifecycleError("unsupported bot control")
    if not isinstance(bot, str) or not bot or Path(bot).name != bot or bot in {".", ".."}:
        raise BotLifecycleError("supply one exact bot ID")
    identity = identity or RuntimeIdentity.current()
    if control == "compact":
        destination, origin = resolve_operation_scope(root=root, fleet=fleet)
        if origin is not None and origin.bot_id == bot:
            return _request_own_compaction(root, identity, destination, origin, bot,
                                           request_id=request_id, cancel=cancel, carry_on=carry_on)
    if carry_on:
        raise BotLifecycleError("--carry-on is only for a bot's own compaction; once another bot's "
                                "is done, send that bot a message")
    if request_id is not None or cancel:
        raise BotLifecycleError("--request-id and --cancel belong to a bot's request "
                                "for its own compaction")
    with mutation_admission(root, identity=identity,
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        with _operation_lock(root, f"bot {control}", fleet, bot):
            destination, origin = resolve_operation_scope(root=root, fleet=fleet)
            if origin is not None and (origin.fleet.name != destination.fleet.name
                                       or origin.bot_id == bot
                                       or origin.bot_id != destination.fleet.manager):
                raise BotLifecycleError("only the selected fleet manager may control another bot")
            if bot not in destination.fleet.bots:
                raise BotLifecycleError("bot is not declared in the selected active fleet")
            binding = _current_bot_binding(root, release, destination, bot, adapter)
            adapter, manager = binding.adapter, binding.manager
            declaration, entry, declarations, spec = (binding.declaration, binding.entry,
                                                       binding.declarations, binding.spec)
            binding.verify_configuration()
            unit = _observed(root, declarations, adapter, entry["target"], Path(entry["installed"]))
            if not unit.installed:
                raise BotLifecycleError("bot is not enrolled in its selected native unit")
            session = _session_state(adapter, spec, entry["installed"], entry["target"])
            if session != "ready":
                raise BotLifecycleError("private bot session is not ready", unavailable=True)
            if control == "compact":  # an interrupt ends the step the stop waits for
                _refuse_while_stopping(root, spec.bot_dir, bot)
                heed_note(spec.bot_dir, bot, done="compacted",
                          by=f"bot:{origin.fleet.name}/{origin.bot_id}" if origin is not None else "operator")
            try:
                submitted = _submit_control(root, spec, adapter, control)
            except (OSError, subprocess.SubprocessError) as exc:
                raise BotLifecycleError("bot control outcome is unknown", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"]) from exc
            if not submitted:
                raise BotLifecycleError("bot control outcome is unknown", effect_attempted=True,
                                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"])
            if control == "interrupt":
                _close_interrupted_turn(bot, spec.bot_dir)
            return _bot_result(BotControlResult, release, destination.fleet.name, bot, _release_id(release),
                                    entry["target"], control, "submitted")


def _close_interrupted_turn(bot: str, bot_dir: Path) -> None:
    """An interrupt's Escape ends the turn, and Claude Code runs no Stop hook for it,
    so the turn-open flag (turn-marker.sh) would outlive the turn, and a later resumed
    start would read the cancelled turn as one a restart cut off. Once the Escape is
    submitted the flag goes. If the Escape did not cancel the turn, its next tool call
    opens the flag again (bot-vitals.sh). A flag that cannot be removed is said on
    stderr; the interrupt stays submitted."""
    try:
        (bot_dir / "data" / ".turn-open").unlink(missing_ok=True)
    except OSError as exc:
        if sys.stderr is None:  # Closed when Python started: print would write to stdout.
            return
        try:
            print(f"bot interrupt {bot}: data/.turn-open was not removed ({exc.strerror or exc}); "
                  "a resumed start may send a recovery prompt for the interrupted turn",
                  file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # A closed or broken stderr: the line is lost, and the interrupt stays submitted.


def _record_lifecycle(root: Path, fleet: str, bot: str, event: str, *, by: str,
                      reason: str | None, request_id: str, changed: bool,
                      remaining_processes: int | None = None) -> str:
    """The plane's audit row for a stop or a start (#2243). The sweep reads the local stop
    record, not this row. A stop whose session was still exiting when its wait ended says
    how many processes were left (#2981)."""
    data = {"by": by, "reason": reason, "request_id": request_id, "changed": changed}
    if remaining_processes is not None:
        data["remaining_processes"] = remaining_processes
    return _lifecycle_row(root, fleet, bot, event, data)


def _record_restart(root: Path, fleet: str, bot: str, *, by: str, cause: str, fresh: bool, ready: bool,
                    request_id: str) -> str:
    """The plane's row for a restart, written once it is over (#1583). ``by`` is ``check_operator``'s answer.
    ``cause`` comes from the environment, so it counts as it does for the start itself (`_start_cause_word`):
    one lowercase word, or none was proved. ``ready`` is False when the new session was not proved."""
    return _lifecycle_row(root, fleet, bot, "bot_restarted", {
        "by": by, "cause": cause if re.fullmatch("[a-z]+", cause) else "unattributed",
        "fresh": fresh, "ready": ready, "request_id": request_id})


def _lifecycle_row(root: Path, fleet: str, bot: str, event: str, data: dict) -> str:
    """Record one row: "committed", or "degraded" when the plane did not take it. Never raises:
    no stop, start or restart may depend on the plane."""
    try:
        from .plane.emit_api import emit_batch
        from .plane.fleet_events import fleet_event_request

        raw = fleet_event_request(event, fleet=fleet, subject_kind="actor", subject=f"bot:{fleet}/{bot}",
                                  source="lifecycle", key=data["request_id"], data=data)
        recorded = emit_batch(root, [raw], require_commit=True)[0]
        return "committed" if recorded.status in {"committed", "duplicate"} else "degraded"
    except Exception:
        return "degraded"


def _started(root: Path, fleet: str, bot: str, bot_dir: Path, by: str, request_id: str, *,
             changed: bool) -> tuple[str | None, bool | None]:
    """A start that left the bot running: the unit is back, so the stop record goes,
    and a start that changed something or cleared a record leaves a bot_started row.
    Returns the row's recording, and True when the record could not be removed."""
    try:
        cleared, kept = clear_stop(bot_dir), None
    except OSError:
        cleared, kept = False, True
    if not (changed or cleared):
        return None, kept
    return _record_lifecycle(root, fleet, bot, "bot_started", by=by, reason=None,
                             request_id=request_id, changed=changed), kept


def _unit_state(adapter, installed, target, effect_attempted):
    try:
        return adapter.unit_state(installed, target)
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        raise BotLifecycleError("bot native state is unavailable",
                                effect_attempted=effect_attempted, unavailable=True) from exc


def _confirm_stopped(adapter, installed, target, socket_path, *, effect_attempted=False,
                     settle_s=0):
    state = _unit_state(adapter, installed, target, effect_attempted)
    if state not in {("not-found", "not-found", "inactive"), ("unchanged", "unloaded", "inactive")}:
        raise BotLifecycleError("bot de-enrollment is not established",
                                effect_attempted=effect_attempted)
    try:
        assert_quiescent(adapter, installed_file=installed, target=target, socket_path=socket_path,
                         settle_s=settle_s)
    except (RuntimeEvidenceError, OSError) as exc:
        # #2981: the unit is gone and inactive, and processes its session started are
        # still in its cgroup: that session is still exiting. Any other refusal, or a
        # count that cannot be read, keeps the answer below (its reason is #2259's).
        processes = (remaining_processes(adapter, installed, target)
                     if state.load == "not-found" else None)
        if processes:
            raise SessionStillExiting(processes, settle_s=settle_s,
                                      effect_attempted=effect_attempted) from exc
        raise BotLifecycleError("bot native/session quiescence is unavailable",
                                effect_attempted=effect_attempted, unavailable=True) from exc


def _confirm_running(adapter, installed, target, manager, *, session_ready=False,
                     effect_attempted=False):
    state = _unit_state(adapter, installed, target, effect_attempted)
    expected = "unchanged" if manager == "Darwin" else "enabled"
    if (state != (expected, "loaded", "active")
            and not (manager == "Darwin" and state == ("unchanged", "loaded", "inactive") and session_ready)):
        raise BotLifecycleError("bot native enrollment is not active",
                                effect_attempted=effect_attempted)


def check_operator(destination, origin, bot: str, *, self_child: bool = False) -> str:
    """Who asks, as the records name them: the operator, or the lead of this bot's team.
    Never a bot for itself, except the child of its own restart."""
    if origin is not None and (origin.fleet.name != destination.fleet.name
                               or (bot == origin.bot_id and not self_child)
                               or (bot != origin.bot_id and origin.bot_id != destination.fleet.manager)):
        raise BotLifecycleError("only the selected fleet manager may operate another bot")
    if bot not in destination.fleet.bots:
        raise BotLifecycleError("bot is not declared in the selected active fleet")
    return f"bot:{origin.fleet.name}/{origin.bot_id}" if origin is not None else "operator"


def stop_label(destination, bot: str) -> str:
    """The service label that names a bot's stop request (stop_request.py)."""
    return build_supervision_spec(destination.fleet.bots[bot], destination.fleet, destination.paths).label


def _give_way(root: Path, label: str, bot: str, *, effect_attempted: bool = False) -> None:
    """A start or restart never brings back a bot that is to stop."""
    try:
        waiting = stop_request.read_request(root, label) is not None
    except stop_request.StopRequestError:
        waiting = True
    if waiting:
        raise BotLifecycleError(f"{bot} is stopping, so nothing brings it back; use bot start {bot} to keep it",
                                skip_reason="stopping", effect_attempted=effect_attempted)


def _give_way_to_a_change(root: Path, fleet: str, *, effect_attempted: bool = False) -> None:
    """No bot of a team starts while a change takes one of them off it: until that is through, the team stays down."""
    if planned_restart.taking_off(root, fleet) is not None:
        raise BotLifecycleError(f"a bot is being taken off {fleet}; start it when that is done",
                                effect_attempted=effect_attempted, busy=True)


def heed_note(bot_dir: Path, bot: str, *, by: str, done: str) -> None:
    """Whoever would restart, start, stop or compact a bot asks here first; ``done`` says which."""
    note = leave_alone.standing(bot_dir)
    if note is not None:
        raise LeftAlone(bot, note, by=by, done=done)


def _start_past_stop(root: Path, label: str, bot: str, *, by: str, asked_ns: int) -> bool:
    """A start clears a stop asked for before it, and gives way to a later one. Says
    whether there was one to clear."""
    if not stop_request.request_path(root, label).exists():
        return False
    try:
        if stop_request.clear_for_start(root, label, by=by, asked_ns=asked_ns) is None:
            return True
    except stop_request.StopRequestDenied as exc:
        raise BotLifecycleError(f"{exc}", skip_reason="stopping") from exc
    except stop_request.StopRequestError:
        # One nobody can read: a person's start removes it, as a person's cancel does.
        if by == "operator":
            try:
                stop_request.withdraw(root, label)
            except stop_request.StopRequestError as exc:
                raise BotLifecycleError(str(exc)) from exc
            return True
        raise BotLifecycleError(f"{bot} may be stopping: its stop cannot be read", unavailable=True) from None
    raise BotLifecycleError(f"{bot} was asked to stop after this start; it stops", skip_reason="stopping")


def _lead_with_a_stop(destination, bot: str | None) -> tuple[str, str] | None:
    lead = destination.fleet.manager
    if bot == lead or lead not in destination.fleet.bots:
        return None
    label = stop_label(destination, lead)
    return (lead, label) if stop_request.request_path(destination.paths.root, label).exists() else None


def _refuse_past_team_stop(destination, bot: str, *, by: str) -> None:
    waiting = _lead_with_a_stop(destination, bot)
    try:
        if waiting:
            stop_request.refuse_past_team_stop(destination.paths.root, waiting[1], by=by)
    except stop_request.StopRequestDenied as exc:
        raise BotLifecycleError("a person asked for this team to stop; a bot cannot start one of its bots",
                                skip_reason="stopping") from exc
    except stop_request.StopRequestError:
        pass  # nobody can read it, so nothing carries it out


def keep_lead(destination, bot: str | None, *, by: str, asked_ns: int) -> str | None:
    """A bot of the team runs on, so a lead that was to stop after its team does too."""
    waiting = _lead_with_a_stop(destination, bot)
    try:
        if waiting and stop_request.leave_team_stop(destination.paths.root, waiting[1], by=by, asked_ns=asked_ns):
            return waiting[0]
    except (OSError, stop_request.StopRequestError):
        pass  # the bot runs all the same; the every-minute job looks at the lead again
    return None


def _start_ahead_of_stop(root: Path, fleet: str | None, bot: str, asked_ns: int) -> bool:
    """Take back an older stop that has not begun; the look then finds it gone. Everything
    else is for the check under the lock."""
    if not stop_request.any_on_record(root):
        return False
    destination, origin = resolve_operation_scope(root=root, fleet=fleet)
    by, label = check_operator(destination, origin, bot), stop_label(destination, bot)
    if not stop_request.request_path(root, label).exists():
        return False
    try:
        return stop_request.clear_for_start(root, label, by=by, asked_ns=asked_ns, locked=False) is None
    except stop_request.StopRequestError:
        return False


def _is_stopping(root: Path, fleet: str | None, bot: str) -> bool:
    """A stop pressed after the one a start took back: then nobody may read that it is gone.
    Asked while an error is reported, so it never raises: not knowing counts as stopping."""
    try:
        if not stop_request.any_on_record(root):
            return False
        destination, _ = resolve_operation_scope(root=root, fleet=fleet)
        return stop_request.request_path(root, stop_label(destination, bot)).exists()
    except Exception:
        return True


@contextmanager
def _saying_the_stop_is_gone(gone):
    """A start refused after it took a stop back has to say so, unless a newer stop is why."""
    try:
        yield
    except Exception as exc:
        exc.stop_withdrawn = gone()
        raise


def _refuse_while_stopping(root: Path, bot_dir: Path, bot: str) -> None:
    """Before anything is recorded or typed: the send itself would be refused."""
    if stop_request.takes_nothing_new(root, bot_dir):
        raise BotLifecycleError(f"a stop is on record for {bot}, so nothing was sent; "
                                f"bot status {bot} says what it waits for", skip_reason="stopping")


def _stop_look(root: Path, fleet: FleetConfig, spec, adapter) -> tuple[str | None, str | None]:
    """A recorded stop shares the sender's lock. Only a missing or idle session can stop."""
    from .message_transport import TransportDestination, compaction_lease
    from .paths import tmux_socket_for_bot
    from .standalone import codex_pane, pane_state
    from .standalone.pane_process import background_command, matches_pattern
    from .standalone.pane_send import Pane, send_lock

    bot_dir = spec.bot_dir
    tmpdir = spec.environment["TMUX_TMPDIR"]
    data = bot_dir / "data"
    deadline = time.monotonic() + 45
    unreadable = ("unreadable_screen", None)

    try:
        if not bot_dir.is_absolute() or tmux_socket_for_bot(bot_dir) != spec.label:
            return unreadable
        selected = fleet.bots.get(bot_dir.name)
        if selected is None:
            return unreadable
        destination = TransportDestination(root, fleet.name, spec.label, bot_dir.name, Path(tmpdir))
        pane = Pane(destination.socket, destination.session)
        tmux = adapter._tmux()
        if not tmux:
            return unreadable

        def read(action, target, *args):
            return adapter._invoke([tmux, "-L", pane.socket, action, "-t", target, *args],
                                   max(0, deadline - time.monotonic()), tmux_tmpdir=tmpdir)

        def capture(*flags):
            result = read("capture-pane", pane.target, "-p", *flags)
            return None if result.returncode else result.stdout.encode()

        session = read("has-session", f"={pane.session}")
        if session.returncode:
            if any(word in session.stderr for word in (
                    "no server running", "can't find session", "No such file or directory")):
                return None, None
            return unreadable

        # Let a queued turn open in the gap just after a turn ends.
        opened = data / ".turn-open"
        ended = data / ".turn-ended"
        if ended.exists() and not opened.exists():
            raw = os.environ.get("COMPACT_TURN_SETTLE_S", "")
            settle = int(raw) if re.fullmatch("[0-9]+", raw) else 10
            wait = int(ended.stat().st_mtime) + settle - int(time.time())
            if 0 < wait <= settle:
                if wait >= deadline - time.monotonic():
                    return "step", None
                time.sleep(wait)
        with send_lock(root, pane, look=True) as acquired:
            if not acquired:
                return "unsent_message", None
            if compaction_lease(adapter.package, destination) is not None:
                return "compaction", None
            if opened.exists():
                return "step", None
            if selected.agent_cli == "codex":
                reason = codex_pane.stop_wait(capture)
            elif selected.agent_cli == "claude":
                frame = pane_state.read_frame(capture)
                busy = matches_pattern(frame or "", os.environ.get("KEEPALIVE_BUSY_PATTERNS"))
                reason = pane_state.stop_wait(frame, extra_busy=busy)
            else:
                return unreadable
            if reason != "background_command":
                return reason, None
            try:
                owner = read("list-panes", pane.target, "-F", "#{pane_pid}")
                name = None if owner.returncode else background_command(owner.stdout.strip())
            except (OSError, ValueError, subprocess.SubprocessError):
                name = None  # A missing name never cancels the wait.
            return reason, name or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return unreadable


def _begin_stop(root: Path, fleet: FleetConfig, spec, adapter, request_id: str, *, look: bool):
    """The stop on record, begun; or a pair of what it waits for, noted on it; or None when
    it was taken back. Under the lifecycle lock, just before the first effect."""
    while True:
        standing = stop_request.read_request(root, spec.label)
        if standing is None or standing.request_id != request_id:
            return None
        if look and standing.mode == stop_request.AFTER_STEP and not standing.begun:
            reason, on = _stop_look(root, fleet, spec, adapter)
            if reason is not None:
                noted = stop_request.looked(root, spec.label, request_id=request_id, waits_for=reason,
                                            waits_on=on)
                if noted is not None and noted.mode == stop_request.AFTER_STEP:
                    return reason, on
                continue  # taken back, or changed to --now, during the look
        begun = stop_request.begin(root, spec.label, request_id=request_id, mode=standing.mode)
        if begun is not None:
            return begun


@dataclass(frozen=True)
class AskedStart:
    """A bot whose start was asked for, and what ``watch_start`` has to know of it."""
    bot: str
    #: By when it has to be ready, on ``time.monotonic()``: counted from the asking, with its unit's own wait.
    until: float
    fence: str
    request_id: str
    stop_withdrawn: bool
    #: True when the record of the stop that it undoes could not be removed.
    stop_record_kept: bool | None


def _ready(root, adapter, release, bot, spec, target, ceiling, fence):
    """Wait until this start has reported ready, and say how. Raises for a bot that waits for a person."""
    readiness = _native(adapter, "svc_activation_bot_ready", root, spec.bot_dir,
                        str(ceiling), fence, spec.environment["TMUX_TMPDIR"], timeout=ceiling + 30)
    if readiness == "no-token":
        raise TelegramTokenMissing(bot, spec.bot_dir / ".env",
                                   release_id=_release_id(release), **_provenance(release), target=target)
    if seen := first_use.answered(readiness):
        raise BotWaitsAtFirstUse(bot, seen, spec.bot_dir, release_id=_release_id(release), **_provenance(release),
                                 target=target)
    if readiness not in {"bridge-ready", "session-ready"}:
        raise BotLifecycleError("bot native readiness outcome is unknown",
                                effect_attempted=True, unavailable=True)
    return readiness


def stops_on_record(root: Path, bot_dir: Path) -> frozenset:
    """The stops that a start pressed now undoes, by request id: the one that waits and the one carried out."""
    return frozenset({(read_stop(bot_dir) or {}).get("request_id"),
                      getattr(stop_request.on_record(root, bot_dir), "request_id", None)})


def watch_start(*, root: Path, fleet: str | None, asked: AskedStart, _asked_ns: int,
                _expected_provenance) -> BotLifecycleResult:
    """The second half of a start that was only asked for (Linux): wait until the bot is ready and prove it.

    The lock was free in between, so a stop pressed since the start wins, whether it still waits or was carried
    out already: then the bot is left alone.
    """
    bot = asked.bot
    with mutation_admission(root, identity=RuntimeIdentity.current(),
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release, \
            _operation_lock(root, "bot start", fleet, bot):
        if (_release_id(release), _provenance(release)) != _expected_provenance:
            raise BotLifecycleError("the configuration changed while the team was starting")
        destination, origin = resolve_operation_scope(root=root, fleet=fleet)
        by = check_operator(destination, origin, bot)
        _give_way(root, stop_label(destination, bot), bot)
        binding = _current_bot_binding(root, release, destination, bot, None)
        adapter, spec, target = binding.adapter, binding.spec, binding.entry["target"]
        installed = Path(binding.entry["installed"])
        if planned_restart.active(spec.bot_dir, root):
            raise BotLifecycleError(planned_restart.describe(bot))
        if not _observed(root, binding.declarations, adapter, target, installed).installed:
            if read_stop(spec.bot_dir) is not None:
                raise BotLifecycleError(f"{bot} was stopped while its team was starting; it stays down",
                                        skip_reason="stopping")
            raise BotLifecycleError("the bot's unit is gone since its start was asked for", unavailable=True)
        # Its team came up beside it, so one whose time is over gets only one more look.
        ceiling = max(10, math.ceil(asked.until - time.monotonic()))
        try:
            readiness = _ready(root, adapter, release, bot, spec, target, ceiling, asked.fence)
            _confirm_running(adapter, installed, target, binding.manager, effect_attempted=True)
        except (TelegramTokenMissing, BotWaitsAtFirstUse):
            raise
        except (BotLifecycleError, RuntimeEvidenceError, InventoryError, OSError) as exc:
            raise BotLifecycleError("bot start effect or readiness proof is incomplete", effect_attempted=True,
                                    release_id=_release_id(release), **_provenance(release), target=target) from exc
        recording = _record_lifecycle(root, destination.fleet.name, bot, "bot_started", by=by, reason=None,
                                      request_id=asked.request_id, changed=True)
        return _bot_result(BotLifecycleResult, release, destination.fleet.name, bot, _release_id(release), target,
                           "running", True, readiness.replace("-", "_"), "not_applicable", recording=recording,
                           stop_record_kept=asked.stop_record_kept, stop_withdrawn=asked.stop_withdrawn or None,
                           lead_kept=keep_lead(destination, bot, by=by, asked_ns=_asked_ns))


def set_bot_running(*, root: Path, fleet: str | None, bot: str, running: bool,
                    restart: bool = False, ceiling: int | None = None,
                    identity: RuntimeIdentity | None = None,
                    adapter: Adapter | None = None, _self_child: bool = False,
                    _on_lock=None, reason: str | None = None, _request_id: str | None = None,
                    _expected_provenance=None, fresh: bool = False, adopt: bool = False,
                    _asked_ns: int | None = None, _stops_known: frozenset | None = None,
                    _ask: bool = False, before_stop=None) -> BotLifecycleResult | AskedStart:
    """Start, stop or restart one exact selected bot; prove native effects.

    A start or restart continues the exact native session unless ``fresh`` asks
    for a new one, which resumes from the bot's saved handoff (#2696). A start
    takes it as a restart does: the way out for a bot whose start refuses to
    continue its session (#2713).

    A stop here is at once. ``_request_id`` names the stop on record it carries out
    (bot_stop.py), which may let the bot's step finish first: then the state is
    ``stopping`` and nothing was stopped. ``_asked_ns`` is when a start that takes several
    bots was asked for: a stop pressed since then wins. ``_stops_known`` are the stops on record
    at that moment (``stops_on_record``): one carried out since then stands too.

    ``before_stop`` is told what a fresh restart's new session will find (`_fresh_handoff`), while the old one runs.

    With ``_ask`` (Linux, a plain start) the start is only asked for: every check comes first as ever, and
    the answer is what ``watch_start`` has to know. A bot that runs already is told as ever.
    """
    asked_ns = time.time_ns() if _asked_ns is None else _asked_ns
    if adopt and (not running or fresh or restart):
        raise BotLifecycleError("--adopt requires bot start without --fresh")
    if restart and not running:
        raise BotLifecycleError("restart requires a running target")
    if fresh and not running:
        raise BotLifecycleError("a stop chooses no session")
    if reason is not None and running:
        raise BotLifecycleError("a reason is recorded only for a stop")
    try:
        reason = check_reason(reason)
    except StopRecordError as exc:
        raise BotLifecycleError(str(exc)) from exc
    if ceiling is not None and (not restart or isinstance(ceiling, bool)
                                or not isinstance(ceiling, int) or ceiling <= 0):
        raise BotLifecycleError("restart ceiling must be a positive integer")
    if not isinstance(bot, str) or not bot or Path(bot).name != bot or bot in {".", ".."}:
        raise BotLifecycleError("supply one exact bot ID")
    if restart and not _self_child:
        destination, origin = resolve_operation_scope(root=root, fleet=fleet)
        if origin is not None and origin.bot_id == bot:
            if origin.fleet.name != destination.fleet.name or bot not in destination.fleet.bots:
                raise BotLifecycleError("self restart target differs from generated origin")
            heed_note(destination.paths.bot_runtime(bot), bot, by=f"bot:{origin.fleet.name}/{bot}", done="restarted")
            return _schedule_self_restart(root=root, fleet=destination.fleet.name,
                                          bot=bot, ceiling=ceiling, fresh=fresh,
                                          bot_dir=destination.paths.bot_runtime(bot))
    identity = identity or RuntimeIdentity.current()
    # Before the lock, which the every-minute job holds while it looks at a stopping bot: a
    # start pressed in that moment is told "busy", and must still beat the older stop.
    kept_running = running and not restart and _start_ahead_of_stop(root, fleet, bot, asked_ns)
    with _saying_the_stop_is_gone(lambda: kept_running and not _is_stopping(root, fleet, bot)), \
            mutation_admission(root, identity=identity,
                               expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        with _operation_lock(root, "bot restart" if restart else "bot start" if running else "bot stop", fleet, bot):
            if (_expected_provenance is not None
                    and (_release_id(release), _provenance(release)) != _expected_provenance):
                raise BotLifecycleError("self restart configuration changed before admission")
            if _on_lock is not None:
                _on_lock()
            destination, origin = resolve_operation_scope(root=root, fleet=fleet)
            by = check_operator(destination, origin, bot, self_child=restart and _self_child)
            if running:
                _give_way_to_a_change(root, destination.fleet.name)
            if _self_child and (not restart or origin is None or origin.bot_id != bot):
                raise BotLifecycleError("self restart lost its exact generated origin")
            label = stop_label(destination, bot)

            def heed():
                heed_note(destination.paths.bot_runtime(bot), bot, by=by,
                          done="restarted" if restart else "started" if running else "stopped")
            if _request_id is None:  # a stop on record was asked for before the note, or past it
                heed()
            if restart:
                _give_way(root, label, bot)
            elif running:
                bot_dir = destination.paths.bot_runtime(bot)
                if (getattr(stop_request.on_record(root, bot_dir), "begun", False)
                        and planned_restart.held_by_update(bot_dir, root)):
                    # The update leaves it down, so clearing the stop would strand it.
                    raise BotLifecycleError(f"{bot} is being stopped while an update runs; "
                                            "start it when the update is done", busy=True)
                carried_out = read_stop(bot_dir)
                if (_stops_known is not None and carried_out is not None
                        and carried_out.get("request_id") not in _stops_known):
                    raise BotLifecycleError(f"{bot} was stopped after this start; it stays down",
                                            skip_reason="stopping")
                _refuse_past_team_stop(destination, bot, by=by)
                kept_running |= _start_past_stop(root, label, bot, by=by, asked_ns=asked_ns)
            elif (_request_id is not None
                    and planned_restart.held_by_update(destination.paths.bot_runtime(bot), destination.paths.root)):
                raise BotLifecycleError("an update is restarting this bot", busy=True)
            if running and planned_restart.active(destination.paths.bot_runtime(bot), destination.paths.root):
                # The update holds this bot and starts it itself; a second start would race it.
                raise BotLifecycleError(f"{planned_restart.describe(bot)}; there is nothing to start. "
                                        "Messages sent to it meanwhile reach it when it is back.")

            def lead_kept():  # once the bot runs: a start that fails leaves the lead's stop alone
                return None if restart else keep_lead(destination, bot, by=by, asked_ns=asked_ns)
            binding = _current_bot_binding(root, release, destination, bot, adapter)
            adapter, manager = binding.adapter, binding.manager
            declaration, entry, declarations, spec = (binding.declaration, binding.entry,
                                                       binding.declarations, binding.spec)
            installed = Path(entry["installed"])
            socket = Path(spec.environment["TMUX_TMPDIR"]) / f"tmux-{os.getuid()}" / spec.label
            unit = _observed(root, declarations, adapter, entry["target"], installed)
            request_id = str(uuid4())
            resumed = False
            if not running and _request_id is not None:
                standing = stop_request.read_request(root, label)
                resumed = standing is not None and standing.begun
                # With no unit nothing of ours runs the bot: this only records the stop,
                # and never waits.
                begun = _begin_stop(root, destination.fleet, spec, adapter, _request_id,
                                    look=bool(unit.installed))
                if not isinstance(begun, stop_request.StopRequest):
                    waits_for, waits_on = begun or (None, None)
                    return _bot_result(BotLifecycleResult, release, destination.fleet.name, bot,
                                       _release_id(release), entry["target"],
                                       "stopping" if begun else "running", False, "not_checked",
                                       waits_for=waits_for, waits_on=waits_on)
                by, reason, request_id = begun.by, begun.reason, begun.request_id
            if not running:
                # #2243: the stop door always records that the stop was meant, and
                # first, so no sweep sees the unit file gone without the record.
                # fleet-pulse reads this record, never the plane row below, so a
                # stop made while the plane is down stays quiet. A record that
                # cannot be written does not hold the stop up.
                try:
                    write_stop(spec.bot_dir, by=by, reason=reason, request_id=request_id)
                    recorded = True
                except (StopRecordError, OSError):
                    recorded = False
                exiting = None
                if unit.installed:
                    effect_begun = False
                    try:
                        _bot_effect(adapter.bot_disenroll, "svc_bot_disenroll_exact", declaration.source, installed,
                                entry["target"], spec.bot_dir, spec.label,
                                spec.environment["TMUX_TMPDIR"])
                        effect_begun = True
                        _confirm_stopped(adapter, installed, entry["target"], socket,
                                         effect_attempted=True, settle_s=_STOP_SETTLE_S)
                        after = _observed(root, declarations, adapter, entry["target"], installed)
                        if after.installed:
                            raise BotLifecycleError("bot unit remains installed")
                    except SessionStillExiting as exc:
                        exiting = exc
                    except (BotLifecycleError, RuntimeEvidenceError, InventoryError, OSError) as exc:
                        attempted = effect_begun or (isinstance(exc, BotLifecycleError)
                                                     and exc.effect_attempted)
                        if not attempted:
                            # refused before any effect: nothing was stopped
                            try:
                                clear_stop(spec.bot_dir)
                                if _request_id is not None:
                                    stop_request.give_back(root, label, request_id=_request_id)
                            except (OSError, stop_request.StopRequestError):
                                pass
                        stage = str(exc) if isinstance(exc, BotLifecycleError) else type(exc).__name__
                        raise BotLifecycleError(f"bot stop refused or proof is incomplete: {stage}",
                                                effect_attempted=attempted,
                                                stop_refused=getattr(exc, "stop_refused", False),
                                                stop_on_record=getattr(
                                                    stop_request.on_record(root, spec.bot_dir), "begun", False),
                                                unavailable=True,
                                                release_id=_release_id(release), **_provenance(release),
                                                target=entry["target"]) from exc
                else:
                    try:
                        _confirm_stopped(adapter, installed, entry["target"], socket,
                                         settle_s=_STOP_SETTLE_S)
                    except SessionStillExiting as exc:
                        exiting = exc
                    except BotLifecycleError:
                        # Something still runs with no unit to stop it by. Refused before any
                        # effect, so it has not begun, unless an earlier try took the unit away.
                        if _request_id is not None and not resumed:
                            try:
                                stop_request.give_back(root, label, request_id=_request_id)
                            except (OSError, stop_request.StopRequestError):
                                pass
                        raise
                row = _record_lifecycle(root, destination.fleet.name, bot, "bot_stopped", by=by,
                                        reason=reason, request_id=request_id,
                                        changed=bool(unit.installed),
                                        remaining_processes=exiting.processes if exiting else None)
                try:
                    stop_request.withdraw(root, label)  # carried out, or overtaken by this stop
                except (OSError, stop_request.StopRequestError):
                    pass  # still there, so the every-minute job runs this same stop again
                if exiting is not None:
                    # #2981: every native step ran and the unit is gone; only the session it
                    # stopped outlasted the wait. The stop is made, so its record stays and
                    # its row is written, and the answer says to wait and run it again.
                    raise SessionStillExiting(exiting.processes, settle_s=exiting.settle_s,
                                              effect_attempted=exiting.effect_attempted,
                                              recording=row if recorded else "degraded",
                                              release_id=_release_id(release), **_provenance(release),
                                              target=entry["target"]) from exiting
                return _bot_result(BotLifecycleResult, release, destination.fleet.name, bot, _release_id(release),
                                          entry["target"], "stopped", bool(unit.installed), "not_running",
                                          recording=row if recorded else "degraded")
            binding.verify_configuration()
            if adopt and unit.installed:
                raise BotLifecycleError("--adopt requires a ready bot with no installed service")
            if restart:
                # A deliberate stop removed supervision. Restart may bounce only
                # an already enrolled exact unit; bot start owns re-enrollment.
                if not unit.installed:
                    raise BotLifecycleError("bot is de-enrolled; use bot start",
                                            skip_reason="de_enrolled",
                                            release_id=_release_id(release), **_provenance(release),
                                            target=entry["target"])
                properties = dict(unit.properties)
                if (manager == "Linux" and properties.get("UnitFileState") == "disabled"
                        or manager == "Darwin" and properties.get("EnabledState") == "disabled"):
                    raise BotLifecycleError("bot native unit is disabled; use bot start",
                                            skip_reason="disabled",
                                            release_id=_release_id(release), **_provenance(release),
                                            target=entry["target"])
                native_state = properties.get("ActiveState")
                if native_state in {"failed", "activating"} and manager == "Linux":
                    raise BotLifecycleError(f"bot native state is {native_state}; "
                                            f"use bot stop {bot} --now, then bot start {bot}")
                if native_state not in {"active", "inactive"}:
                    raise BotLifecycleError(f"bot native state is {native_state or 'unknown'}; wait or inspect the exact unit",
                                            unavailable=True)

            def give_way():
                _give_way(root, label, bot)
                _give_way_to_a_change(root, destination.fleet.name)
                heed()
            handoff = "fresh_session" if fresh else "not_applicable"
            restart_checkpoint = None
            if restart:
                session = _session_state(adapter, spec)
                if session not in {"ready", "absent"}:
                    raise BotLifecycleError("current bot session observation is indeterminate",
                                            unavailable=True)
                if _self_child:
                    if session != "ready":
                        raise BotLifecycleError("self restart lost its private live session",
                                                unavailable=True)
                    restart_checkpoint = _planned_restart_handoff(spec.bot_dir, spec.label,
                                             spec.environment["TMUX_TMPDIR"], adapter, give_way)
                    handoff = "native_session"
                elif session == "ready":
                    # A planned live bounce must retain context before the
                    # existing native restart can terminate its private pane.
                    try:
                        restart_checkpoint = _planned_restart_handoff(spec.bot_dir, spec.label,
                                                 spec.environment["TMUX_TMPDIR"], adapter, give_way)
                    except BotLifecycleError as exc:
                        if exc.skip_reason is not None:
                            raise
                        raise BotLifecycleError(str(exc), unavailable=True) from exc
                    handoff = "native_session"
                # An absent/dead session cannot produce a fresh checkpoint.
                # Its native recovery restores whatever was durably saved;
                # this branch makes no claim that new context was captured.
                if fresh:
                    # A fresh session replaces the retained one in every case
                    # above and resumes from the saved handoff instead (#2696).
                    if _self_child:
                        # The idle wait above can outlast the handoff it began with.
                        _fresh_self_handoff(spec.bot_dir)
                    handoff = "fresh_session"
            stop_first = False
            if unit.installed and not restart:
                props = dict(unit.properties)
                if (props.get("ActiveState") == "active"
                        or manager == "Darwin" and props.get("ActiveState") == "inactive"):
                    session = _session_state(adapter, spec)
                    # A bot that waits at one of Claude's first-use screens has started no session, and its
                    # process never learns that a person has been past them since. So this start replaces it.
                    waits = session != "absent" and first_use.waiting(adapter, spec.bot_dir) is not None
                    if session == "ready" and not waits:
                        if fresh:
                            raise BotLifecycleError("bot is running its current session; "
                                                    "bot restart --fresh replaces it")
                        _confirm_running(adapter, installed, entry["target"], manager,
                                         session_ready=True)
                        recording, kept = _started(root, destination.fleet.name, bot, spec.bot_dir,
                                                   by, request_id, changed=False)
                        return _bot_result(BotLifecycleResult, release, destination.fleet.name, bot, _release_id(release),
                                                  entry["target"], "running", False,
                                                  "current_session_ready",
                                                  recording=recording, stop_record_kept=kept,
                                                  stop_withdrawn=kept_running or None, lead_kept=lead_kept())
                    if fresh:
                        # #2713: loaded with no ready session, as a start the service
                        # manager keeps relaunching leaves it: stopped first, below.
                        stop_first = True
                    elif session != "absent" and not waits:
                        raise BotLifecycleError("current bot session readiness is indeterminate; "
                                                "inspect the session or explicitly restart",
                                                unavailable=True)
                elif (props.get("ActiveState") == "inactive"
                      or manager == "Linux" and props.get("ActiveState") == "failed"):
                    try:
                        assert_quiescent(adapter, installed_file=installed,
                                         target=entry["target"], socket_path=socket)
                    except (RuntimeEvidenceError, OSError) as exc:
                        raise BotLifecycleError("stopped bot session cannot be proved quiet",
                                                unavailable=True) from exc
                elif props.get("ActiveState") == "activating":
                    if not fresh:
                        raise BotLifecycleError(f"bot native state is {props['ActiveState']}; "
                                                f"use bot stop {bot} --now, then bot start {bot}")
                    stop_first = True  # a start its service manager keeps retrying (#2713)
                else:
                    raise BotLifecycleError(f"bot native state is {props.get('ActiveState') or 'unknown'}; wait or inspect the exact unit",
                                            unavailable=True)
            elif adopt:
                # Only the manager must be quiet here. The private session is
                # the orphan we will preserve and bring under supervision.
                _confirm_stopped(adapter, installed, entry["target"], None)
                session = _session_state(adapter, spec, installed, entry["target"])
                if session != "ready":
                    raise BotLifecycleError("--adopt requires a ready private session")
            elif not unit.installed:
                _confirm_stopped(adapter, installed, entry["target"], socket)
            # systemctl restart and enable --now block through the unit's
            # ExecStartPre stagger, so the enroll call gets that delay on top
            # of its own 30 s (#2087). Read before the fence: no effect yet.
            enroll_budget = unit_start_budget(declaration.source, declaration.source.read_bytes())
            fence_args = (root, spec.bot_dir) if ceiling is None else (root, spec.bot_dir, str(ceiling))
            fence = _native(adapter, "svc_activation_bot_fence", *fence_args).split("\t")
            if len(fence) != 2 or not fence[0].isdigit() or not fence[1]:
                raise BotLifecycleError("bot readiness fence is incomplete")
            from .native_session import (checkpoint_account, confirm, renew, verify_live,
                                         NativeSessionError)
            if adopt:
                restart_checkpoint = save_planned_checkpoint(
                    spec.bot_dir, spec.label, spec.environment["TMUX_TMPDIR"], adapter,
                    operation_id="adopt:" + request_id, give_way=give_way)
                # The idle wait may outlast the original observations.
                binding.verify_configuration()
                _confirm_stopped(adapter, installed, entry["target"], None)
                handoff = "native_session"
            if restart_checkpoint is not None:
                try:
                    if adopt and "provider_start" not in restart_checkpoint["session"]:
                        from .native_session import observe, verify
                        verify(spec.bot_dir, restart_checkpoint)
                        live = observe(adapter, spec.bot_dir, spec.label, spec.environment["TMUX_TMPDIR"])
                        if not live["idle"] or live["process"] != restart_checkpoint["session"]["process"]:
                            raise NativeSessionError("orphan process changed or became busy before stop")
                    else:
                        verify_live(spec.bot_dir, restart_checkpoint, adapter)
                except (NativeSessionError, InventoryError, OSError, subprocess.SubprocessError) as exc:
                    raise BotLifecycleError(str(exc), unavailable=True) from exc
            expected_session = None
            if adopt:
                give_way()
                _bot_effect(adapter.stop_private_server, "private server stop", spec.bot_dir, spec.label,
                            spec.environment["TMUX_TMPDIR"])
                _confirm_stopped(adapter, installed, entry["target"], socket,
                                 effect_attempted=True, settle_s=_STOP_SETTLE_S)
                expected_session = restart_checkpoint["session"]
            elif stop_first:
                # #2713: bot stop, then bot start --fresh, as one command. The job is
                # stopped as bot stop stops it, without a stop record: a start that
                # fails after this leaves the bot reported down, never meant stopped.
                stopping = False
                try:
                    _bot_effect(adapter.bot_disenroll, "svc_bot_disenroll_exact", declaration.source, installed,
                            entry["target"], spec.bot_dir, spec.label,
                            spec.environment["TMUX_TMPDIR"])
                    stopping = True
                    _confirm_stopped(adapter, installed, entry["target"], socket,
                                     effect_attempted=True, settle_s=_STOP_SETTLE_S)
                    if _observed(root, declarations, adapter, entry["target"], installed).installed:
                        raise BotLifecycleError("bot unit remains installed")
                except SessionStillExiting as exc:
                    # The stop door's own answer (#2981): the unit is gone and only its
                    # session outlasted the wait. Nothing was renewed or started yet.
                    raise SessionStillExiting(exc.processes, settle_s=exc.settle_s,
                                              effect_attempted=True,
                                              release_id=_release_id(release), **_provenance(release),
                                              target=entry["target"]) from exc
                except (BotLifecycleError, RuntimeEvidenceError, InventoryError, OSError) as exc:
                    stage = str(exc) if isinstance(exc, BotLifecycleError) else type(exc).__name__
                    raise BotLifecycleError(
                        f"bot start --fresh could not first stop the job that has no ready session: {stage}",
                        effect_attempted=stopping or (isinstance(exc, BotLifecycleError)
                                                      and exc.effect_attempted),
                        stop_refused=getattr(exc, "stop_refused", False),
                        unavailable=True, release_id=_release_id(release), **_provenance(release),
                        target=entry["target"]) from exc
            saved = saved_age = None
            if fresh and not _self_child:  # a bot's own restart has said it in its answer
                saved, saved_age = _fresh_handoff(adapter, spec.bot_dir)
                if restart and before_stop is not None:
                    before_stop(destination.fleet.name, saved, saved_age)
            # A stop asked for since this began wins, and so does a note, while there is a session to
            # leave alone: the last look before the effect.
            _give_way(root, label, bot, effect_attempted=stop_first or adopt)
            _give_way_to_a_change(root, destination.fleet.name, effect_attempted=stop_first or adopt)
            if not (stop_first or adopt):
                heed()
            if fresh:
                # Last before the effect, so a refusal above keeps the retained
                # session. The launch starts the new identity as a fresh session.
                try:
                    expected_session = renew(spec.bot_dir, spec.label, spec.environment["TMUX_TMPDIR"],
                                             checkpoint_account(spec.bot_dir, spec.label, adapter))
                except (NativeSessionError, InventoryError, OSError, subprocess.SubprocessError) as exc:
                    raise BotLifecycleError(str(exc), unavailable=True,
                                            effect_attempted=stop_first) from exc
            # Why this start happens, for the unit's start-bot.sh: the rolling or
            # weekly restart's cause, else self where the bot restarts itself,
            # else operator. The enroll verb notes it just before the call that
            # starts the unit, and drops it if that call fails, so a refusal
            # above leaves no note.
            cause = os.environ.get("CLAUDLOBBY_START_CAUSE") or ("self" if _self_child else "operator")
            stopped = read_stop(spec.bot_dir)

            def restarted(ready):  # a bot's own restart gets here in the child that outlives the session
                return _record_restart(root, destination.fleet.name, bot, by=by, cause=cause, fresh=fresh,
                                       ready=ready, request_id=request_id) if restart else None
            try:
                _bot_effect(adapter.bot_enroll, "svc_bot_enroll_exact", declaration.source, installed, entry["target"],
                        spec.bot_dir, cause, *((True,) if _ask else ()), timeout=enroll_budget)
                _observed(root, declarations, adapter, entry["target"], installed)
                if _ask:
                    # The record of the stop that this start undoes goes now: if nobody gets to watch the bot,
                    # it counts as one that should run, never as one that somebody stopped.
                    kept = None
                    try:
                        clear_same_stop(spec.bot_dir, stopped)
                    except OSError:
                        kept = True
                    delay = enroll_budget - 30  # what unit_start_budget adds for the unit's own wait
                    return AskedStart(bot, time.monotonic() + int(fence[0]) + delay, fence[1], request_id,
                                      kept_running, kept)
                readiness = _ready(root, adapter, release, bot, spec, entry["target"], int(fence[0]), fence[1])
                session_ready = False
                if manager == "Darwin":
                    session_ready = _session_state(adapter, spec) == "ready"
                    if not session_ready:
                        raise BotLifecycleError("current bot session readiness is indeterminate",
                                                effect_attempted=True, unavailable=True)
                _confirm_running(adapter, installed, entry["target"], manager,
                                 session_ready=session_ready, effect_attempted=True)
                if expected_session is not None:
                    # SessionStart must confirm the identity selected before launch.
                    confirm(spec.bot_dir, expected=expected_session)
            except (TelegramTokenMissing, BotWaitsAtFirstUse) as exc:
                exc.recording = restarted(False)
                raise
            except (BotLifecycleError, RuntimeEvidenceError, InventoryError, OSError,
                    NativeSessionError) as exc:
                raise BotLifecycleError("bot restart effect or readiness proof is incomplete" if restart
                                        else "bot start effect or readiness proof is incomplete",
                                        effect_attempted=True, recording=restarted(False),
                                        release_id=_release_id(release), **_provenance(release),
                                        target=entry["target"]) from exc
            recording, kept = (restarted(True), None) if restart else _started(
                root, destination.fleet.name, bot, spec.bot_dir, by, request_id, changed=True)
            return _bot_result(BotLifecycleResult, release, destination.fleet.name, bot, _release_id(release),
                                      entry["target"], "running", True,
                                      readiness.replace("-", "_"), handoff,
                                      recording=recording, stop_record_kept=kept,
                                      stop_withdrawn=kept_running or None, lead_kept=lead_kept(),
                                      saved_handoff=saved, saved_handoff_age_s=saved_age)
