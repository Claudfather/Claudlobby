"""Best-effort, recording-independent alert for an ordinary message write failure.

The public message operation owns when to call this adapter.  This module does
not inspect Plane, record a message, retry one, or discover an authoring fleet.
It shares the pane worker with ordinary delivery and never emits its own Plane event.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import os
import re
import stat
import subprocess
import sys
import threading
import time
from typing import Literal, Mapping
from uuid import UUID

from .config import AlertSender, manager_alert_target
from .context import Context
from .message_transport import TransportDestination, _StartedFailure, _run, _submit
from .standalone.resources import PackageResources


ChannelStatus = Literal["submitted", "carrier_accepted", "suppressed", "failed", "unconfigured"]
# A caller resolves these from the manager's .env tiers.
_TIER_KEYS = frozenset({"TELEGRAM_GROUP_CHAT_ID", "TELEGRAM_STATE_DIR", "TELEGRAM_BOT_TOKEN"})
# _environment reads these from the active fleet.yaml `fleet_pulse:` block, where
# fleet-pulse reads them too, so an alert and the pulse escalate to one target (#2234).
_FLEET_PULSE_KEYS = frozenset({"FLEET_PULSE_ESCALATION_CHAT_ID", "FLEET_PULSE_ESCALATION_STATE_DIR",
                               "FLEET_PULSE_RENOTIFY_AFTER_S", "FLEET_PULSE_REARM_WINDOW_S"})
_ALERT_KEYS = _TIER_KEYS | _FLEET_PULSE_KEYS
_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"


@dataclass(frozen=True)
class ChannelOutcome:
    status: ChannelStatus
    debounce_available: bool | None  # None when the attempt could not establish availability.
    reason: str | None = None


@dataclass(frozen=True)
class RecordingAlertOutcome:
    manager: ChannelOutcome
    telegram: ChannelOutcome


@dataclass(frozen=True)
class RecordingAlertClear:
    manager: bool
    telegram: bool


def _validate(context: Context, package: PackageResources, manager: TransportDestination) -> None:
    if not isinstance(context, Context) or not isinstance(package, PackageResources):
        raise ValueError("active Context and selected PackageResources required")
    if not isinstance(manager, TransportDestination):
        raise ValueError("frozen manager destination required")
    if context.paths.seed or context.paths.root != manager.root or context.fleet.name != manager.fleet:
        raise ValueError("manager destination differs from active fleet context")
    expected = context.fleet.manager
    if manager.session != expected or manager.socket != f"{context.fleet.service_prefix}.{expected}":
        raise ValueError("manager destination differs from active fleet manager")
    if context.paths.package != package:
        raise ValueError("selected package differs from active context")


def _environment(context: Context, manager: TransportDestination,
                 trusted_tiers: Mapping[str, str]) -> tuple[dict[str, str], AlertSender | None]:
    """The native child's environment, and the sender ``manager_alert_target``
    picked for it: None when a declared pair, or no pair at all, applies."""
    if not isinstance(trusted_tiers, Mapping) or any(
        key not in _ALERT_KEYS or not isinstance(value, str) or "\0" in value
        for key, value in trusted_tiers.items()
    ):
        raise ValueError("alert tier values must be explicitly resolved and allowlisted")
    env = {"PATH": _PATH, "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(manager.root),
           "FLEET_NAME": manager.fleet, "TMUX_TMPDIR": str(manager.tmux_tmpdir),
           "TMPDIR": str(manager.tmux_tmpdir), "HOME": str(manager.root / "state/recording-alert-home"),
           "PLANE_EMIT_DISABLED": "1", "PLANE_MSG_ID": ""}
    env.update(trusted_tiers)
    pulse = context.fleet.fleet_pulse.env() if context.fleet.fleet_pulse is not None else {}
    env.update({key: pulse[key] for key in _FLEET_PULSE_KEYS if key in pulse})
    sender = None
    if not env.get("FLEET_PULSE_ESCALATION_CHAT_ID") and not (
            env.get("TELEGRAM_GROUP_CHAT_ID") and env.get("TELEGRAM_STATE_DIR")):
        # No pair is declared, in fleet.yaml or the tiers: the manager's own chat,
        # from the active Context (#2654), sent as the manager when it can send
        # there, else as the first other channel bot in it (#3127), the rule the
        # shell resolver applies. The pair replaces a partial tier pair whole, and
        # no tier token rides it, so tg-post reads the sender's own token and
        # nothing splits the pair (#1771). A chat declared without its sender is
        # still refused, as the pulse refuses it.
        target = manager_alert_target(context.fleet, require_token_file=True)
        if target is not None:
            env["TELEGRAM_GROUP_CHAT_ID"], sender = target
            env["TELEGRAM_STATE_DIR"] = sender.state_dir
            env.pop("TELEGRAM_BOT_TOKEN", None)
    return env, sender


def _acquire_episode_lock(state, fleet: str, channel: str, deadline: float,
                          episode: str = "recording_degraded") -> tuple[int | None, str]:
    """Hold one kernel lock for the entire native decision and send.

    An unavailable lock means persistence is untrustworthy and the caller may
    attempt a single unmarked alert. Contention expiry is different: another
    writer may already be sending, so the caller must send nothing.
    """
    fd = None
    try:
        if state.parent.is_symlink() or state.is_symlink():
            raise OSError("redirected alert state")
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not state.is_dir():
            raise OSError("alert state is not a directory")
        path = state / f"{fleet}.{episode}_{channel}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("alert lock is not owned private state")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd, "acquired"
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.close(fd)
                    return None, "contended"
                time.sleep(min(0.025, remaining))
    except OSError:
        if fd is not None:
            os.close(fd)
        return None, "unavailable"


def _repeat_words(seconds: int, notice: int) -> str:
    """The same repeat wording that brief recognizes from the fleet sweep."""
    if notice < 2 or seconds < 60:
        return ""
    minutes = seconds // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    elapsed = " ".join(f"{n} {unit}" for n, unit in
                       [(days, "d"), (hours, "h"), (0 if days else minutes, "min")] if n)
    suffix = "th" if 11 <= notice % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(notice % 10, "th")
    return f"Still true after {elapsed}, {notice}{suffix} notice."


def _mark(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as stream:
        stream.write(text)


def _episode(marker, recipient, renotify, window, *, count):
    """Read the existing recipient|rearm and since|count records under the episode lock."""
    now = int(time.time())
    exists = marker.is_file()
    rearm = 0
    if exists:
        seen, _, last = marker.read_text().rstrip("\n").partition("|")
        if re.fullmatch("[0-9]+", last):
            rearm = int(last)
        if recipient != seen:
            if window and now - rearm <= window:
                return None
            rearm = now
        elif not renotify or now - int(marker.stat().st_mtime) <= renotify:
            return None
    if not count:
        return rearm, None
    history = marker.with_name(marker.name + ".since")
    if history.exists():
        match = re.fullmatch(r"([0-9]{1,10})\|([0-9]{1,9})\n?", history.read_text())
        if not match:
            return rearm, None
        since, sent = map(int, match.groups())
        if exists or not sent:
            return rearm, (since, sent)
    elif exists:
        return rearm, None  # Older marker without a known start.
    _mark(history, f"{now}|0\n")
    return rearm, (now, 0)


def _run_channel(package, manager, channel, message, env, marker, episode, renotify, rearm, deadline, runner, incident=None):
    """One bounded attempt. Only success buys silence for this recipient."""
    def run(command):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        return (runner or _run)(command, input=b"", env=env, timeout=remaining)

    # A startup failure is rearmed by a successful read, never by elapsed
    # time or a replacement manager. Both checks run under the channel lock.
    if incident and marker is not None and marker.is_file() and marker.read_text().strip() == incident:
        return ChannelOutcome("suppressed", True)

    if channel == "manager":
        env = {key: value for key, value in env.items() if key not in _ALERT_KEYS}
        frame = run(["tmux", "-L", manager.socket, "display-message", "-p", "-t",
                     f"={manager.session}:", "#{session_created}-#{pane_pid}"])
        if frame.returncode or not re.fullmatch(rb"[0-9]+-[0-9]+\n?", frame.stdout):
            return ChannelOutcome("failed", None)
        recipient = f"{manager.socket}:{manager.session}:{frame.stdout.decode().strip()}"
    else:
        # Never fall back to another bot or borrow the normal token for escalation.
        if env.get("FLEET_PULSE_ESCALATION_CHAT_ID"):
            env["TELEGRAM_GROUP_CHAT_ID"] = env["FLEET_PULSE_ESCALATION_CHAT_ID"]
            env["TELEGRAM_STATE_DIR"] = env.get("FLEET_PULSE_ESCALATION_STATE_DIR", "")
            env.pop("TELEGRAM_BOT_TOKEN", None)
        chat, directory = env.get("TELEGRAM_GROUP_CHAT_ID"), env.get("TELEGRAM_STATE_DIR")
        if not chat or not directory:
            return ChannelOutcome("unconfigured", None)
        recipient = "sha256:" + hashlib.sha256(f"{chat}|{directory}".encode()).hexdigest()

    saved = None
    if marker is not None and not incident:
        try:
            decision = _episode(marker, recipient, renotify, rearm, count=episode == "recording_degraded")
        except (OSError, ValueError):
            marker = None
        else:
            if decision is None:
                return ChannelOutcome("suppressed", True)
            rearm, saved = decision
            if saved:
                since, sent = saved
                if words := _repeat_words(int(time.time()) - since, sent + 1):
                    message += (" " if message.endswith(".") else ". ") + words

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ChannelOutcome("failed", None, "deadline")
    if channel == "manager":
        result = _submit(manager, message.encode(), env, timeout=remaining, runner=runner)
        status = "submitted" if result.status == "submitted" else "failed"
    else:
        result = run([str(package.native / "tg-post.sh"), message])
        status = "carrier_accepted" if result.returncode == 0 else "failed"

    if marker is not None and status != "failed":
        try:
            _mark(marker, incident or f"{recipient}|{rearm}")
            if saved:
                _mark(marker.with_name(marker.name + ".since"), f"{since}|{sent + 1}\n")
        except OSError:
            marker = None
    return ChannelOutcome(status, marker is not None)


def notify_recording_degraded(
    context: Context, package: PackageResources, manager: TransportDestination, *,
    request_id: str, component: str, at: datetime, trusted_tiers: Mapping[str, str],
    timeout_per_channel: float = 8, runner=None,
) -> RecordingAlertOutcome:
    """Page once per fleet/channel episode; caller keeps the ordinary result.

    ``trusted_tiers`` contains only values already resolved by the operation
    owner for this active fleet.  No ambient bot identity, token, chat or shell
    startup setting crosses into the native process.  Neither channel depends
    on the other's result; each gets its own bounded process-group lifetime.
    """
    _validate(context, package, manager)
    if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
        raise ValueError("canonical request UUID required")
    if not isinstance(component, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", component):
        raise ValueError("literal component required")
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("aware alert time required")
    if isinstance(timeout_per_channel, bool) or not 0 < timeout_per_channel <= 30:
        raise ValueError("channel timeout must be in (0, 30]")
    component_label = component.replace("_", " ").replace("-", " ")
    message = (f"FLEET ALERT: {component_label} persistence could not be confirmed; "
               f"root={context.paths.root} fleet={context.fleet.name} "
               f"time={at.astimezone(timezone.utc).isoformat(timespec='seconds')} "
               f"component={component} request={request_id}. Inspect the request before retrying.")
    return _send_channels(context, package, manager, message=message,
                          trusted_tiers=trusted_tiers, episode="recording_degraded",
                          at=at, component=component, request_id=request_id,
                          pane_s=timeout_per_channel, chat_s=timeout_per_channel, runner=runner,
                          label="recording-alert")


def _send_channels(context: Context, package: PackageResources,
                   manager: TransportDestination, *, message: str,
                   trusted_tiers: Mapping[str, str], episode: str,
                   at: datetime, component: str, request_id: str,
                   pane_s: float, chat_s: float, runner=None,
                   label: str = "fleet-notify", incident: str | None = None,
                   channels: tuple[str, ...] = ("manager", "telegram"), until: float | None = None) -> RecordingAlertOutcome:
    """One exact, independent manager/Telegram carrier path for fleet alerts."""
    env, sender = _environment(context, manager, trusted_tiers)
    if sender is not None and sender.manager_why:
        # A fallback sender is never silent (#3127): this line says who sends and why.
        print(f"{label}: root={context.paths.root} fleet={context.fleet.name} "
              f"alert-sender: {sender.bot_id} sends this fleet alert, not the fleet "
              f"manager: {sender.manager_why}", file=sys.stderr)
    raw_renotify = env.get("FLEET_PULSE_RENOTIFY_AFTER_S", "21600")
    raw_rearm = env.get("FLEET_PULSE_REARM_WINDOW_S", "1800")
    if any(not re.fullmatch(r"[0-9]{1,10}", value) or int(value) > 2_147_483_647
           for value in (raw_renotify, raw_rearm)):
        raise ValueError("renotify interval must be nonnegative seconds")
    def disclose(channel: str, outcome: ChannelOutcome) -> None:
        if outcome.status in ("failed", "unconfigured") or not outcome.debounce_available:
            print(f"{label}: root={context.paths.root} fleet={context.fleet.name} "
                  f"time={at.astimezone(timezone.utc).isoformat(timespec='seconds')} "
                  f"component={component} request={request_id} channel={channel} "
                  f"status={outcome.status} debounce_available="
                  f"{int(outcome.debounce_available) if outcome.debounce_available is not None else 'unknown'}"
                  f" reason={outcome.reason or 'none'}", file=sys.stderr)
    state = manager.root / "state/recording-alerts"
    outcomes = []
    for channel in ("manager", "telegram"):
        if channel not in channels:
            outcomes.append(ChannelOutcome("unconfigured", None, "not_requested"))
            continue
        now = time.monotonic()
        deadline = now + (pane_s if channel == "manager" else chat_s)
        if until is not None:
            deadline = min(deadline, until)
        fd, lock_state = _acquire_episode_lock(state, context.fleet.name, channel, deadline,
                                                episode)
        if lock_state == "contended":
            outcome = ChannelOutcome("failed", None, "lock_timeout")
            disclose(channel, outcome)
            outcomes.append(outcome)
            continue
        marker = None if fd is None else state / f"{context.fleet.name}.{episode}_{channel}"
        try:
            if incident and fd is not None:
                # Last turn on this carrier. Success is still recorded only by the marker.
                os.utime(fd)
            outcome = _run_channel(package, manager, channel, message, dict(env), marker, episode,
                                   int(raw_renotify), int(raw_rearm), deadline, runner, incident)
        except _StartedFailure:
            outcome = ChannelOutcome("failed", None, "outcome_unverified")
        except (OSError, subprocess.SubprocessError):
            outcome = ChannelOutcome("failed", None)
        finally:
            if fd is not None:
                os.close(fd)
        if lock_state == "unavailable":
            outcome = ChannelOutcome(outcome.status, False, "state_unavailable")
        disclose(channel, outcome)
        outcomes.append(outcome)
    return RecordingAlertOutcome(*outcomes)


# The manager's pane gets the time that an ordinary message gets there (message_transport.send): its text may have to
# wait until another sender is done, and then goes in piece by piece. The chat is one request.
_PANE_S = 30
_CHAT_S = 8


def page_start_failures(context: Context, pending: list[tuple[str, str, str]], *, until: float) -> None:
    """Keep each carrier serial and independent, serving deferred bots first next pulse."""
    from .env_tiers import read_tiers
    from .message_context import _transport
    from .standalone.env_files import read

    manager = _transport(context, context.fleet.manager)
    trusted = {}
    for row in read_tiers(context.paths, bot_name=context.fleet.manager, fleet_name=context.fleet.name):
        if row.exists:
            trusted.update((key, value) for key, value in read(row.path).items() if key in _TIER_KEYS)

    def deliver(channel: str) -> None:
        def last_turn(item):
            lock = manager.root / "state/recording-alerts" / f"{manager.fleet}.start_env_{item[0]}_{channel}.lock"
            try:
                return lock.lstat().st_mtime_ns
            except OSError:
                return 0

        for bot, incident, message in sorted(pending, key=last_turn):
            if time.monotonic() >= until:
                print(f"fleet-pulse: startup alerts pending on {channel} at deadline", file=sys.stderr)
                break
            try:
                _send_channels(context, context.paths.package, manager, message=message, trusted_tiers=trusted,
                               episode=f"start_env_{bot}", incident=incident, channels=(channel,),
                               at=datetime.now(timezone.utc), component="start_env_skipped", request_id=incident,
                               pane_s=_PANE_S, chat_s=_CHAT_S, until=until)
            except Exception as exc:
                print(f"fleet-pulse: {bot} {channel} startup alert unresolved ({type(exc).__name__})", file=sys.stderr)

    pane = threading.Thread(target=deliver, args=("manager",))
    pane.start()
    deliver("telegram")
    pane.join()


def send_fleet_notification(context: Context, package: PackageResources,
                            manager: TransportDestination, *, message: str,
                            event: str, request_id: str, at: datetime,
                            trusted_tiers: Mapping[str, str], runner=None,
                            channels: tuple[str, ...] = ("manager", "telegram")) -> RecordingAlertOutcome:
    """Public fleet signal through the same recording-independent carriers; ``channels``
    narrows it to the manager's pane for a notice the owner need not hear."""
    _validate(context, package, manager)
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", event):
        raise ValueError("literal event required")
    if not isinstance(message, str) or not message or "\0" in message:
        raise ValueError("nonempty notification required")
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("aware notification time required")
    _environment(context, manager, trusted_tiers)
    episode = "fleet_notify_" + hashlib.sha256((event + "\0" + message).encode()).hexdigest()[:20]
    return _send_channels(context, package, manager, message=message,
                          trusted_tiers=trusted_tiers, episode=episode, at=at,
                          component=event, request_id=request_id,
                          pane_s=_PANE_S, chat_s=_CHAT_S, runner=runner, channels=channels)


def clear_recording_degraded(context: Context, package: PackageResources,
                             manager: TransportDestination, *, request_id: str,
                             component: str, at: datetime, timeout: float = 5,
                             runner=None) -> RecordingAlertClear:
    """Clear both markers only after the caller confirms an ordinary write."""
    _validate(context, package, manager)
    if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
        raise ValueError("canonical request UUID required")
    if not isinstance(component, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", component):
        raise ValueError("literal component required")
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("aware alert time required")
    def disclose(channel: str, reason: str):
        print(f"recording-alert-clear: root={context.paths.root} fleet={context.fleet.name} "
              f"time={at.astimezone(timezone.utc).isoformat(timespec='seconds')} "
              f"component={component} request={request_id} channel={channel} "
              f"reason={reason}", file=sys.stderr)
    if isinstance(timeout, bool) or not 0 < timeout <= 30:
        disclose("manager", "deadline")
        disclose("telegram", "deadline")
        return RecordingAlertClear(False, False)
    state = manager.root / "state/recording-alerts"
    cleared = []
    for channel in ("manager", "telegram"):
        deadline = time.monotonic() + timeout
        fd, lock_state = _acquire_episode_lock(state, context.fleet.name, channel, deadline)
        if fd is None:
            disclose(channel, "lock_timeout" if lock_state == "contended" else "state_unavailable")
            cleared.append(False)
            continue
        try:
            success = time.monotonic() < deadline
            if success:
                marker = state / f"{context.fleet.name}.recording_degraded_{channel}"
                marker.unlink(missing_ok=True)
                marker.with_name(marker.name + ".since").unlink(missing_ok=True)
        except OSError:
            success = False
        finally:
            os.close(fd)
        if not success:
            disclose(channel, "clear_failed")
        cleared.append(success)
    return RecordingAlertClear(*cleared)
