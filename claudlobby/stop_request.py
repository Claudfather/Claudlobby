"""A stop that waits for the bot to finish its step.

`bot stop` records a request here before it tries anything, and the stop is carried
out from it: by that call when nothing is running, otherwise by the every-minute job.
A closed page or a restarted computer loses nothing, and a stop asked for while another
command holds the lifecycle lock is still carried out.

One JSON line per bot in `<root>/state/stop-requests/<label>.json`. The label is the
bot's service name and its tmux socket name, so a sender holding only the socket can see
that the bot is stopping. The folder itself is the lock; it is held for one read and one
write, never while a bot stops.

- One request per bot. Asking again joins it, and `now` stays once asked for.
- A person's request outranks a bot's: a bot can neither cancel, change nor start past it.
- `begin` is the point of no return, taken under the lifecycle lock just before the first
  effect. From there a cancel is told that the stop has begun. A stop cut short after it
  is still here, and is finished under the same request ID.
- `asked_ns` is the last time anyone asked. A start clears only what was asked before it,
  so the later of a Stop and a Start wins, whichever gets the lock first.
- A stop of a whole team is one request per bot. The lead's is marked ``team``: it goes last,
  and is taken back when one of its bots runs on. A stop pressed for the lead itself is not.

Who may operate which bot is the caller's check, as for every lifecycle command.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import time

from .stdio_json import unique_object
from .stop_record import _BY, StopRecordError, check_reason, replace_json

AFTER_STEP, NOW = "after_step", "now"
#: What keeps a stop waiting: what a look finds, or what kept it from looking.
WAITS_FOR = frozenset({"step", "queued_message", "background_command", "compaction",
                       "unsent_message", "unreadable_screen", "other_command", "update", "failed_try", "team"})
_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,200}")
_MAX_BYTES = 16384


class StopRequestError(ValueError):
    pass


class StopRequestDenied(StopRequestError):
    """A bot tried to undo a stop that a person asked for."""


@dataclass(frozen=True)
class StopRequest:
    request_id: str
    fleet: str
    bot: str
    mode: str
    by: str
    reason: str | None
    requested_ns: int
    asked_ns: int
    begun: bool = False
    # The last look: what the stop waits for, the program's name when it is a
    # background command (never its arguments, which can hold a secret), and when.
    waits_for: str | None = None
    waits_on: str | None = None
    looked_ns: int | None = None
    # A lead's, from a stop of its whole team: it goes last. While ``waits_for`` is
    # ``team`` it still works and takes messages, so its team's last reports reach it.
    team: bool = False


_FIELDS = {field.name for field in fields(StopRequest)}
_REQUIRED = _FIELDS - {"team"}  # which a stop recorded before there were team stops lacks


def _is_bot(by: str) -> bool:
    return by.startswith("bot:")


def _check(request: StopRequest) -> StopRequest:
    texts = (request.request_id, request.fleet, request.bot)
    times = (request.requested_ns, request.asked_ns)
    if (not all(isinstance(text, str) and text and text.isprintable() for text in texts)
            or request.mode not in (AFTER_STEP, NOW)
            or not isinstance(request.by, str) or not _BY.fullmatch(request.by)
            or not all(type(value) is int and 0 <= value < 2**63 for value in times)
            or type(request.begun) is not bool or type(request.team) is not bool
            or request.waits_for is not None and not (
                isinstance(request.waits_for, str) and request.waits_for in WAITS_FOR)
            or request.waits_on is not None and not (
                isinstance(request.waits_on, str) and request.waits_on.isprintable()
                and 0 < len(request.waits_on) <= 64)
            or request.looked_ns is not None and not (
                type(request.looked_ns) is int and 0 <= request.looked_ns < 2**63)):
        raise StopRequestError("the stop request is not valid")
    try:
        check_reason(request.reason)
    except StopRecordError as exc:
        raise StopRequestError(str(exc)) from exc
    return request


def request_path(root: Path, label: str) -> Path:
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        raise StopRequestError("a stop request needs one exact service name")
    return Path(root) / "state/stop-requests" / f"{label}.json"


@contextmanager
def _locked(root: Path, label: str):
    """The bot's request path, with the folder locked, and synced after a change."""
    path = request_path(root, label)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise StopRequestError("only this account may own and change the folder state/stop-requests; "
                                   "make it yours, run chmod 700 on it, then try again")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)  # a copy or a restore opened it; each file is still checked
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(path: Path) -> StopRequest | None:
    from .supervision_inventory import read_bounded_regular

    try:
        info, raw = read_bounded_regular(path, _MAX_BYTES)
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError, ValueError) as exc:
        raise StopRequestError("the stop request cannot be read") from exc
    if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
        raise StopRequestError("the stop request is not private")
    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise StopRequestError("the stop request cannot be read") from exc
    if not isinstance(value, dict) or not _REQUIRED <= set(value) <= _FIELDS:
        raise StopRequestError("the stop request is not valid")
    return _check(StopRequest(**value))


def _write(path: Path, request: StopRequest) -> StopRequest:
    replace_json(path.parent, path.name, asdict(_check(request)))
    return request


def read_request(root: Path, label: str) -> StopRequest | None:
    """The bot's request, or None. Raises StopRequestError when one is there but
    cannot be trusted: it is never carried out, and asking again replaces it."""
    return _read(request_path(root, label))


#: A stop is on record and cannot be read: never carried out, while messages to the bot
#: are still refused, so every view has to say it.
UNREADABLE = "unreadable"


def any_on_record(root: Path) -> bool:
    try:
        return any(name.endswith(".json") for name in os.listdir(Path(root) / "state/stop-requests"))
    except OSError:
        return False


def on_record(root: Path, bot_dir: Path) -> StopRequest | str | None:
    """The stop that waits for this bot, ``UNREADABLE``, or None, for the views. Found by
    the name a sender looks for (lib-common.sh, stop_is_waiting)."""
    from .paths import tmux_socket_for_bot

    try:
        label = tmux_socket_for_bot(Path(bot_dir))
    except ValueError:
        return None
    if not label:
        return None
    try:
        return read_request(root, label)
    except StopRequestError:
        return UNREADABLE


def takes_nothing_new(root: Path, bot_dir: Path) -> bool:
    """Is a stop on record that turns messages away? The shell's twin is stop_is_waiting."""
    standing = on_record(root, bot_dir)
    return standing is not None and getattr(standing, "waits_for", None) != "team"


#: What a stop waits for, in words.
_WORDS = {None: "nobody has looked at it yet",
          "step": "it is in the middle of a step",
          "queued_message": "it has a message queued to answer",
          "background_command": "a command it started is still running",
          "compaction": "its conversation is being compacted",
          "unsent_message": "a message is sitting in its box, not sent",
          "unreadable_screen": "its screen cannot be read",
          "update": "the computer is updating",
          "other_command": "another command is changing a bot on this computer",
          "failed_try": "the last try to stop it did not work",
          "team": "it goes last, once the rest of its team has stopped"}
NOBODY_LOOKS = ("Nothing on this computer is finishing this stop: its every-minute job has not "
                "managed to look at this bot lately.")
#: fleet-pulse's own bound for a live bot the every-minute job stopped looking at
#: (OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD).
_SILENT_S = 600


def nobody_looks(bot_dir: Path, request: StopRequest | None = None, *, now: float | None = None) -> bool:
    """Has the every-minute job, which would finish this stop, stopped looking at the bot?
    It stamps ``data/.observed`` on each look; a bot just started has only ``.spawn``. The
    job's own try at the stop can fail while those looks go on, so a view gives the
    ``request`` too, for when it was last tried."""
    now = time.time() if now is None else now
    if request is not None and now - max(request.requested_ns, request.looked_ns or 0) / 10**9 > _SILENT_S:
        return True
    seen = 0.0
    for name in (".observed", ".spawn"):
        try:
            seen = max(seen, os.stat(Path(bot_dir) / "data" / name).st_mtime)
        except OSError:
            pass
    return now - seen > _SILENT_S


def stopping_when(*, now: bool, waits_for: str | None, begun: bool) -> str:
    """How such a line begins, which is all that the brief's one line for a bot has room for."""
    if begun:
        return "being stopped now"
    if waits_for == "team":
        return "stopping after its team"
    return f"stopping {'as soon as it can' if now else 'after this step'}"


def waiting_line(*, since: str, by: str, now: bool, waits_for: str | None, waits_on: str | None,
                 begun: bool = False) -> str:
    """One stop that waits, in the words every command uses for it."""
    said = f"{stopping_when(now=now, waits_for=waits_for, begun=begun)} (asked {since} by {by})"
    if begun:
        return f"{said}. If that is cut short, it is tried again every minute."
    why = (f"{waits_on}, which it started, is still running" if waits_on and waits_for != "team"
           else _WORDS[waits_for])
    return f"{said}: {why}."


def unreadable_line(bot: str) -> str:
    return (f"a stop is on record here but can't be read; run bot stop {bot} --cancel to clear it, "
            "or --now to stop it. Until then new messages to it are refused.")


def keep_hint(bot: str, *, begun: bool) -> str:
    return f"to bring it back, run bot start {bot} once it is down" if begun else \
        f"to keep it running, run bot stop {bot} --cancel"


def waiting_hints(bot: str, *, now: bool, waits_for: str | None, nobody: bool,
                  begun: bool = False) -> tuple[str, ...]:
    """How a person ends that wait. A stop that has begun is past taking back."""
    keep = f"{keep_hint(bot, begun=begun)}."
    lines = [keep[0].upper() + keep[1:] if now or begun else f"To stop it at once, run bot stop {bot} --now; {keep}"]
    if waits_for == "step" and not (now or begun):
        lines.append("A step somebody cancelled by hand in the bot's own window still counts as running. "
                     "If that is all it is doing, use --now.")
    if nobody:
        lines.append(f"{NOBODY_LOOKS} Use --now, or see that the job is running.")
    return tuple(lines)


def iso(at_ns: int | None) -> str | None:
    return None if at_ns is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at_ns // 10**9))


def ask(root: Path, label: str, *, request_id: str, fleet: str, bot: str, mode: str, by: str,
        reason: str | None = None, now_ns: int | None = None, team: bool = False) -> StopRequest:
    """Record a stop, or join the one that is waiting, and return what now stands. ``team``
    is a lead's own part of a stop of its whole team; any other stop of it goes first."""
    now_ns = time.time_ns() if now_ns is None else now_ns
    asked = _check(StopRequest(request_id=request_id, fleet=fleet, bot=bot, mode=mode, by=by,
                               reason=reason, requested_ns=now_ns, asked_ns=now_ns, team=team,
                               waits_for="team" if team else None))
    with _locked(root, label) as path:
        try:
            standing = _read(path)
        except StopRequestError:
            if _is_bot(by):  # it may be a person's
                raise
            standing = None
        if standing is None:
            return _write(path, asked)
        if _is_bot(by) and not _is_bot(standing.by):
            return standing
        joined = replace(standing, asked_ns=max(now_ns, standing.asked_ns),
                         mode=NOW if NOW in (mode, standing.mode) else AFTER_STEP,
                         reason=standing.reason if reason is None else reason)
        if standing.team and not team:
            joined = replace(joined, team=False, waits_for=None if standing.waits_for == "team" else standing.waits_for)
        if _is_bot(standing.by) and not _is_bot(by):
            joined = replace(joined, by=by, reason=reason)
        return _write(path, joined)


def cancel(root: Path, label: str, *, by: str) -> tuple[str, StopRequest | None]:
    """Withdraw a waiting stop: ``cancelled``, ``begun`` when it is too late, or
    ``none_pending``. A person may also remove a request that cannot be read."""
    with _locked(root, label) as path:
        try:
            standing = _read(path)
        except StopRequestError:
            if _is_bot(by):
                raise
            path.unlink()
            return "cancelled", None
        if standing is None:
            return "none_pending", None
        _may_undo(standing, by)
        if standing.begun:
            return "begun", standing
        path.unlink()
        return "cancelled", standing


def clear_for_start(root: Path, label: str, *, by: str, asked_ns: int,
                    locked: bool = True) -> StopRequest | None:
    """Clear a stop asked for before this start was. Returns the request that stands when
    the stop came later: the start must then give way. The caller holds the lifecycle
    lock, so a stop that had begun is not running now: it was cut short. A caller without
    it (``locked`` false) leaves one that has begun, and is told that it stands."""
    with _locked(root, label) as path:
        standing = _read(path)
        if standing is None:
            return None
        if standing.asked_ns >= asked_ns:
            return standing
        _may_undo(standing, by)
        if standing.begun and not locked:
            return standing
        path.unlink()
        return None


def refuse_past_team_stop(root: Path, label: str, *, by: str) -> None:
    """A bot cannot start one of a team that a person asked to stop. ``label`` is the lead's."""
    standing = read_request(root, label)
    if standing is not None and standing.team:
        _may_undo(standing, by)


def leave_team_stop(root: Path, label: str, *, by: str, asked_ns: int) -> bool:
    """A lead keeps running after all, because a bot of its team does. Only its part of a
    stop of the whole team is taken back, only before it has begun, and never one asked for
    after ``asked_ns``: the later of a stop and a start wins."""
    with _locked(root, label) as path:
        standing = _read(path)
        if standing is None or not standing.team or standing.begun or standing.asked_ns > asked_ns:
            return False
        _may_undo(standing, by)
        path.unlink()
        return True


def _may_undo(standing: StopRequest, by: str) -> None:
    if _is_bot(by) and not _is_bot(standing.by):
        raise StopRequestDenied("a person asked for this stop; a bot cannot undo it")


def looked(root: Path, label: str, *, request_id: str, waits_for: str | None,
           waits_on: str | None = None, now_ns: int | None = None) -> StopRequest | None:
    """Note what the stop is waiting for. None when the request has gone or changed."""
    return _change(root, label, request_id, waits_for=waits_for, waits_on=waits_on,
                   looked_ns=time.time_ns() if now_ns is None else now_ns)


def begin(root: Path, label: str, *, request_id: str, mode: str) -> StopRequest | None:
    """The point of no return, under the lifecycle lock. None when the request has been
    withdrawn or replaced since it was read: then nothing may be stopped. ``mode`` is the
    one the look was taken for, so only ``now`` may skip the look."""
    return _change(root, label, request_id, mode=mode, begun=True, waits_for=None, waits_on=None,
                   looked_ns=time.time_ns())


def give_back(root: Path, label: str, *, request_id: str) -> None:
    """A stop refused before its first effect has not begun: it waits again."""
    _change(root, label, request_id, begun=False, waits_for="failed_try")


def withdraw(root: Path, label: str, *, asked: StopRequest | None = None) -> None:
    """Remove ``asked`` when it has not begun and nobody has asked again since, or, with
    none given, whatever is there: the bot has been stopped by another door."""
    with _locked(root, label) as path:
        if asked is not None:
            standing = _read(path)
            if (standing is None or standing.begun
                    or (standing.request_id, standing.asked_ns, standing.by, standing.mode)
                    != (asked.request_id, asked.asked_ns, asked.by, asked.mode)):
                return
        path.unlink(missing_ok=True)


def _change(root, label, request_id, *, mode=None, **changes):
    with _locked(root, label) as path:
        standing = _read(path)
        if standing is None or standing.request_id != request_id:
            return None
        if mode == NOW != standing.mode:
            return None
        return _write(path, replace(standing, **changes))
