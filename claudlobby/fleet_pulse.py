"""Run the selected fleet's private pulse sweep through runtime admission."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID

from .config import FLEET_PULSE_TIMEOUT_RANGE
from .context import native_environment
from .standalone.installation import UNIT_STARTED_ENV, InstallationError, bots_not_put_back, job_descriptor, sweep_roster
from .operation_context import resolve_operation_scope
from .runtime_admission import mutation_admission, runtime_release_id, runtime_provenance, bound_runtime_release


class FleetPulseError(RuntimeError):
    def __init__(self, reason: str, *, code: str = "unavailable", effect_attempted: bool = False):
        self.code = code
        self.effect_attempted = effect_attempted
        super().__init__(reason)


@dataclass(frozen=True)
class FleetPulseResult:
    fleet: str
    release_id: str | None
    summary_path: Path
    summary: str
    stderr_tail: str
    source_revision: str | None = None
    config_fingerprint: str | None = None


# A tick's cap. Scaled by load per CPU up to MAX_CAP_S, which keeps a run and
# its stop under the default 300 s pulse cadence. Each native entry holds the
# installation runtime-use lock through its command; the updater waits for
# current readers and independently rechecks quiet before changing source.
# A scheduled run's ceiling is the largest cap, counted from its unit's start; the
# unit's TimeoutStartSec= adds the stop's budget, UNIT_MARGIN_S: the grace for the
# sweep's group (bash runs its EXIT traps), the reap, and EXIT_S for the summary and
# the CLI's exit on a loaded host. UNIT_LIMIT_S is that limit at the default ceiling.
# UNIT_STOP_S is the unit's TimeoutStopSec=, waited per systemd kill phase, four at most.
DEFAULT_CAP_S = 120
TERM_GRACE_S = 10
REAP_WAIT_S = 1
EXIT_S = 10
UNIT_MARGIN_S = TERM_GRACE_S + REAP_WAIT_S + EXIT_S
UNIT_LIMIT_S = 254
MAX_CAP_S = UNIT_LIMIT_S - UNIT_MARGIN_S
UNIT_STOP_S = 1


def sweep_cap(configured: int | None, load1: float, cpus: int) -> tuple[int, str]:
    """The sweep's time cap and how it was chosen: fleet.yaml's fleet_pulse.timeout_s,
    clamped to its validated range, else DEFAULT_CAP_S scaled by load per CPU up to
    MAX_CAP_S."""
    if configured is not None:
        low, high = FLEET_PULSE_TIMEOUT_RANGE
        return min(max(configured, low), high), "fleet_pulse.timeout_s"
    cap = int(min(MAX_CAP_S, max(DEFAULT_CAP_S, DEFAULT_CAP_S * load1 / max(cpus, 1))))
    return cap, f"scaled from load1 {load1:.1f} on {cpus} cpus"


def largest_cap(configured: int | None) -> int:
    """The cap at unbounded load: a run's ceiling, counted from its unit's start."""
    return sweep_cap(configured, float("inf"), 1)[0]


def unit_time_limit(configured: int | None) -> int:
    """The pulse unit's TimeoutStartSec=: the run's ceiling plus the stop's budget."""
    return largest_cap(configured) + UNIT_MARGIN_S


def _run_started() -> float:
    """When this run started on the monotonic clock: its unit's start, which the
    native unit entry passes to the command it becomes, this very process
    (claudlobby/standalone/installation.py _exec_git_unit), else now."""
    now = time.monotonic()
    pid, _, started = os.environ.get(UNIT_STARTED_ENV, "").partition(" ")
    with contextlib.suppress(ValueError):
        if int(pid) == os.getpid() and float(started) <= now:
            return float(started)
    return now


def _stop(child: subprocess.Popen) -> None:
    """SIGTERM the sweep's own process group so its traps can clean up, SIGKILL
    whatever is left after a grace period, then wait at most REAP_WAIT_S for the
    sweep to exit. Only the grace waits for its output to end: a process that left
    the group can hold the pipe open for as long as it runs. macOS answers EPERM,
    not ESRCH, when no member of the group can be signaled, such as a sweep that
    exited and is not yet reaped."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.communicate(timeout=TERM_GRACE_S)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=REAP_WAIT_S)


def _record_timeout(path: Path, stopped: str, tail: str) -> None:
    """Leave a summary that says the sweep stopped, and keep the last complete one
    beside it as <fleet>.pulse-summary.last-complete.txt. Written in place of
    composer's atomic writer, whose import costs this path about 0.7 s on an idle
    Pi, and this path runs when the host is slowest; mkstemp creates it 0600."""
    kept = path.with_suffix(".last-complete.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and not path.read_text(encoding="utf-8", errors="replace").startswith("TIMED OUT"):
        os.replace(path, kept)
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    text = (
        f"TIMED OUT: the fleet pulse sweep was stopped {stopped} at {stamp}.\n"
        "Events it recorded before the stop stand. The rest of this tick did not run: "
        "the bots after the stop, the fleet escalation and escalated-task paging.\n"
        + (f"The last complete summary: {kept}\n" if kept.is_file() else "")
        + "Last lines the sweep wrote to stderr:\n" + tail)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise


def _tail(warnings) -> str:
    """The last 4 KiB of the sweep's warnings."""
    warnings.seek(0, os.SEEK_END)
    warnings.seek(max(warnings.tell() - 4096, 0))
    return warnings.read().decode("utf-8", "replace")


def _forward(warnings) -> None:
    """Forward the sweep's warnings to stderr, the unit's journal."""
    warnings.seek(0)
    stream = getattr(sys.stderr, "buffer", None)
    if stream is not None:
        shutil.copyfileobj(warnings, stream)
    else:
        for chunk in iter(lambda: warnings.read(8192), b""):
            sys.stderr.write(chunk.decode("utf-8", "replace"))


def _sweep(command: list[str], env: dict[str, str], *, timeout_s: int | None = None,
           summary_path: Path) -> tuple[str, str, int]:
    """Bound the private sweep by its cap, cut short only so the run ends by its
    ceiling, and preserve its journal warnings."""
    cap, why = sweep_cap(timeout_s, os.getloadavg()[0], os.cpu_count() or 1)
    ceiling, started, now = largest_cap(timeout_s), _run_started(), time.monotonic()
    timeout = min(cap, started + ceiling - now)
    why = f"{why}; the sweep began {now - started:.0f} s into a run capped at {ceiling} s"
    if timeout <= 0:
        raise FleetPulseError(f"private fleet pulse skipped its sweep: no time was left of its run ({why})",
                              code="timeout", effect_attempted=False)
    with tempfile.TemporaryFile() as warnings:
        descriptor = job_descriptor(env)
        if descriptor is None:
            env.pop("CLAUDLOBBY_JOB_FD", None)
        child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                 pass_fds=(descriptor,) if descriptor else (),
                                 stderr=warnings, start_new_session=True)
        try:
            stdout, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _stop(child)
            stopped = f"after {timeout:.0f} s of its {cap} s cap ({why})"
            try:
                # The summary before the journal's copy of the warnings, which a slow
                # journal can hold past the unit's limit.
                _record_timeout(summary_path, stopped, _tail(warnings))
                where = f"its summary records the stop: {summary_path}"
            except OSError as err:
                where = f"its summary was not written ({err}); inspect its events"
            _forward(warnings)
            raise FleetPulseError(f"private fleet pulse timed out {stopped}; {where}",
                                  code="timeout", effect_attempted=True) from exc
        tail = _tail(warnings)
        _forward(warnings)
    # The shell can finish its checks, then time out during cleanup.
    if descriptor is not None and child.returncode == 0:
        with contextlib.suppress(OSError):
            os.write(descriptor, b"exit-ok\n")
    return stdout.decode("utf-8", "replace"), tail, child.returncode


def _not_put_back(installation, bots: Path) -> str:
    """The names of this team's bots that the sweep leaves out: an update could not put their service back, and its own
    alert and reminder say so (#2737). A record that cannot be read leaves out none."""
    from .git_update import read_update
    try:
        return " ".join(sorted(Path(folder).name for folder in bots_not_put_back(read_update(installation))
                               if Path(folder).parent == bots))
    except Exception as exc:
        print(f"fleet-pulse: the update record could not be read, so no bot is left out: {type(exc).__name__}",
              file=sys.stderr)
        return ""


def _remind(installation, roster) -> None:
    """The daily reminder of an unfinished update, which every team's pulse looks after. It never costs a sweep."""
    from .git_update import remind_unfinished
    try:
        remind_unfinished(installation, roster=roster)
    except Exception as exc:
        print(f"fleet-pulse: the daily reminder of an unfinished update failed: {type(exc).__name__}", file=sys.stderr)


def _start_alerts(context, bots, deadline: float) -> None:
    """Consume only admitted bots' redacted observations, never text supplied by a bot."""
    from .recording_alerts import page_start_failure
    from .standalone.start_env import SKIPPED

    pending = []
    for bot in bots:
        try:
            marker = context.paths.bot_runtime(bot) / "data" / SKIPPED
            if not marker.is_file() or marker.is_symlink():
                continue
            incident, source, count = marker.read_text().split()
            if (str(UUID(incident)) != incident or not re.fullmatch(r"(host|root|fleet|bot):[1-9][0-9]*", source)
                    or not re.fullmatch(r"[1-9][0-9]*", count)):
                raise ValueError("invalid start observation")
            pending.append((bot, incident, source, count))
        except (OSError, ValueError) as exc:
            print(f"fleet-pulse: {bot} startup alert unreadable ({type(exc).__name__})", file=sys.stderr)

    # Share the scheduled run across active failures. Unused time passes to
    # later bots, but a stalled manager cannot consume the Telegram budget.
    for index, (bot, incident, source, count) in enumerate(pending):
        now = time.monotonic()
        if now >= deadline:
            print(f"fleet-pulse: {len(pending) - index} startup alerts pending at deadline", file=sys.stderr)
            break
        until = now + (deadline - now) / (len(pending) - index)
        tier, line = source.split(":")
        try:
            page_start_failure(context, bot, incident,
                               f"FLEET ALERT [{context.fleet.name}] {bot} skipped {count} unsupported "
                               f".env line(s) at startup, first at {tier} line {line}. Run config validate.",
                               until=until)
        except Exception as exc:
            print(f"fleet-pulse: {bot} startup alert unresolved ({type(exc).__name__})", file=sys.stderr)


def _pulse_notices(installation, roster, context, deadline):
    _remind(installation, roster)
    _start_alerts(context, roster.teams[context.fleet.name][1], deadline)


def pulse_fleet(*, root: Path, fleet: str | None) -> FleetPulseResult:
    with mutation_admission(root, expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        destination, origin = resolve_operation_scope(root=root, fleet=fleet)
        if origin is not None and (origin.fleet.name != destination.fleet.name
                                   or origin.bot_id != destination.fleet.manager):
            raise FleetPulseError("only the selected fleet manager may pulse its fleet", code="conflict")
        bound_runtime_release(destination.paths.package, generated=origin is not None)
        native = destination.paths.lib / "fleet-pulse.sh"
        if native != destination.paths.package.runtime_native / "fleet-pulse.sh":
            raise FleetPulseError("pulse owner differs from the selected release",
                                  code="release_mismatch")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDLOBBY_SWEEP_")}
        env.update(native_environment(destination.paths, current=release),
                   CLAUDLOBBY_PRIVATE_PULSE_RUNTIME="1",
                   CLAUDLOBBY_UPDATE_HELD_BOTS=_not_put_back(release.installation, destination.paths.runtime_bots))
        try:
            roster = sweep_roster(release.installation, release.snapshot)
            if (os.environ.get(UNIT_STARTED_ENV, "").partition(" ")[0] == str(os.getpid())
                    and os.environ.get("CLAUDLOBBY_SWEEP_GENERATION", roster.generation) != roster.generation):
                raise InstallationError("published supervision roster changed after scheduled admission")
            env.update(roster.environment(destination.fleet.name, env.get("FLEET_ROOT")))
        except InstallationError as exc:
            raise FleetPulseError(str(exc)) from exc
        summary_path = (destination.paths.root / "state/pulse" /
                        f"{destination.fleet.name}.pulse-summary.txt")
        pulse = destination.fleet.fleet_pulse
        # Beside the sweep: a carrier that does not answer takes nothing of the sweep's time.
        deadline = _run_started() + largest_cap(pulse.timeout_s if pulse else None)
        reminder = threading.Thread(target=_pulse_notices, args=(release.installation, roster, destination, deadline),
                                    daemon=True)
        reminder.start()
        try:
            summary, stderr_tail, returncode = _sweep([str(native), destination.fleet.name], env,
                                                      timeout_s=pulse.timeout_s if pulse else None,
                                                      summary_path=summary_path)
        except OSError as exc:
            raise FleetPulseError("private fleet pulse could not start", effect_attempted=False) from exc
        finally:
            reminder.join(max(0, deadline + TERM_GRACE_S + REAP_WAIT_S - time.monotonic()))
            if reminder.is_alive():
                print("fleet-pulse: notices still pending at exit", file=sys.stderr)
        if returncode:
            if "published supervision roster" in stderr_tail:
                raise FleetPulseError("published supervision roster changed or unavailable", effect_attempted=True)
            raise FleetPulseError("private fleet pulse failed; inspect its events and state/pulse summary",
                                  effect_attempted=True)
        return FleetPulseResult(destination.fleet.name, runtime_release_id(release), summary_path,
                                summary, stderr_tail, **runtime_provenance(release))
