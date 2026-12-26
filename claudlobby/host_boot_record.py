"""Each start of the computer on record once, with how the boot before it ended (#1644, #995).

The hourly host health check runs `tick`, and `host boots` reads what it recorded. It reads and records only:
nothing is sent, and nothing on the computer is changed. A probe answers for the computer: `LinuxBoot` from
/proc and the journal, `MacBoot` from what `sysctl` and `last` print.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import time

STATE = Path("state") / "host-boot-record.json"
LOCK = Path("state") / "host-boot-record.lock"
CLOCK_WAIT_SECS = 3600  # a computer that never gets a network time is recorded after an hour, and says so
_TAIL_LINES = 200
_SHUTDOWN_TARGETS = {f"{name}.target" for name in ("shutdown", "poweroff", "reboot", "halt", "kexec", "final")}
_SHUTDOWN_BEGUN = "98268866d1d54a499c4e98921d93bc40"  # the journal's ID for "System shutdown initiated"
_HOST = "_host"  # the plane files what is about the computer under this name
# Newest first. Never pruned: one row a boot.
_BOOTS_SQL = ("SELECT detail FROM events INDEXED BY idx_events_fleet_system"
              " WHERE kind = 'system' AND fleet_uid = ? AND event = 'host_rebooted' ORDER BY ingest_seq DESC")


class BootRecordError(Exception):
    """The starts on record cannot be read."""


def tick(root: Path, probe, *, record, now: float | None = None) -> str:
    """One pass: put this boot on record when it is not there yet.

    `record(request)` raises when the record did not take it. Returns one line for the log and never raises:
    the health check goes on whatever happens here.
    """
    try:
        with _lock(root / LOCK) as held:
            if not held:
                return "boot record: another pass has it"
            return _pass(root / STATE, probe, record, time.time() if now is None else now)
    except Exception as exc:
        return f"boot record: not done ({type(exc).__name__}: {exc})"


def _pass(path: Path, probe, record, now: float) -> str:
    boot = probe.boot_id()
    if not boot:
        return "boot record: this start cannot be identified, nothing recorded"
    state = _read(path)
    before = state.get("boot_id")
    pending = [one for one in state.get("pending") or [] if isinstance(one, dict) and one.get("boot_id")]
    waiting = state.get("waiting")
    waiting = waiting if isinstance(waiting, dict) and waiting.get("boot_id") else None
    if waiting and waiting["boot_id"] != boot:  # it ended before the clock was set: on record as it was read
        pending.append(waiting)
        before, waiting = waiting["boot_id"], None
    if before != boot:
        up = probe.uptime()
        if up is None:
            return "boot record: the time of this start cannot be read, nothing recorded"
        synced = probe.clock_synced()
        entry = {**(waiting or _boot_before(probe, boot, before, state.get("last_pass"))), "boot_id": boot,
                 "started_at": _iso(now - up), "clock": "confirmed" if synced else "not confirmed"}
        if synced is False and up < CLOCK_WAIT_SECS:
            # Kept now: a computer that starts again before its clock is set would leave no trace of this start.
            _save(path, {"boot_id": before, "last_pass": _iso(now), "pending": pending, "waiting": entry})
            return "boot record: waiting for the clock to be set"
        pending.append(entry)
    state = {"boot_id": boot, "last_pass": _iso(now), "pending": pending}
    # Saved before it is recorded: what was read about the last boot is read once, and a boot the record did
    # not take is still there after the next start. A state that cannot be saved costs a repeat, which the record
    # knows by its event id; one that cannot be saved across two starts gives the next row an older start's end.
    _save(path, state)
    if not pending:
        return "boot record: nothing new"
    for done, entry in enumerate(pending):
        try:
            record(_request(entry))
        except Exception as exc:
            _save(path, {**state, "pending": pending[done:]})
            return f"boot record: the record did not take it ({exc}), tried again on the next pass"
    _save(path, {**state, "pending": []})
    return f"boot record: recorded the start of {pending[-1]['started_at']}"


def _boot_before(probe, boot: str, before: str | None, last_pass: str | None) -> dict:
    """What is read once about the boot before this one."""
    ended, wrote = probe.ended(before) if before else ("not known", None)
    by = "journal" if wrote else None
    if not wrote and last_pass:
        wrote, by = last_pass, "health check"
    return {"before_boot_id": before, "ended": ended, "last_wrote": wrote, "last_wrote_by": by,
            "boots_between": probe.between(before, boot) if before else None}


def _request(entry: dict) -> dict:
    from .plane import ids
    from .plane.fleet_events import fleet_event_request

    host = socket.gethostname()
    material = f"host-boot:{host}:{entry['boot_id']}"  # one boot, one row, however often it is told
    return fleet_event_request("host_rebooted", fleet=_HOST, subject_kind="host", subject=host,
                               source="host-health-check", event_id=ids.derive_uid("ev", material), key=material,
                               occurred_at=entry["started_at"], data=entry)


def record_on_plane(root: Path):
    """The `record` that `tick` is given on a real computer."""
    def record(request: dict) -> None:
        from .plane import emit_api
        from .runtime_admission import RuntimeIdentity, mutation_admission

        with mutation_admission(root, identity=RuntimeIdentity.current(),
                                expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")):
            emit_api.emit_batch(root, [request], require_commit=True)
    return record


def read_boots(root: Path) -> list[dict]:
    """Every start on record, newest first."""
    from .plane.db import open_ro
    from .plane.identity import lookup
    from .plane.schema_state import require_current_schema

    conn, why = open_ro(root)
    if conn is None:
        raise BootRecordError(why or "the Plane cannot be opened")
    try:
        require_current_schema(conn)
        host = lookup(conn, "fleet", _HOST)
        boots = []
        for (detail,) in conn.execute(_BOOTS_SQL, (host,)).fetchall() if host else ():
            with suppress(ValueError, KeyError, TypeError):  # another writer's event can be anything
                data = json.loads(detail)["data"]
                if data["boot_id"] and isinstance(data["started_at"], str) and data["started_at"]:
                    boots.append(data)
        return boots
    except (sqlite3.Error, RuntimeError) as exc:
        raise BootRecordError(f"the Plane cannot be read: {exc}") from exc
    finally:
        conn.close()


def boot_lines(boots: list[dict]) -> list[str]:
    """What `host boots` prints of `read_boots`."""
    if not boots:
        return ["No start of this computer is on record"]
    lines = [f"Starts of this computer on record since {boots[-1]['started_at']}, newest first:"]
    for boot in boots:
        row = boot["started_at"]
        if boot.get("clock") != "confirmed":
            row += " (clock not confirmed)"
        row += f"  before it: {boot.get('ended') or 'not known'}"
        if boot.get("last_wrote"):
            row += f", last wrote {boot['last_wrote']} ({boot.get('last_wrote_by')})"
        if between := boot.get("boots_between"):
            row += f", {between} start{'' if between == 1 else 's'} between not on record"
        lines.append(row)
    return lines


def this_computer():
    return LinuxBoot() if sys.platform.startswith("linux") else MacBoot()


@contextmanager
def _lock(path: Path):
    """True while this pass alone reads, saves and records."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _read(path: Path) -> dict:
    with suppress(OSError, ValueError):
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    return {}


def _save(path: Path, state: dict) -> None:
    with suppress(OSError):
        fresh = path.with_name(path.name + ".new")
        fresh.write_text(json.dumps(state), encoding="utf-8")
        os.replace(fresh, path)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(argv: list[str]) -> str | None:
    """What the command printed, or None when it could not be run or failed."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


class LinuxBoot:
    def __init__(self, run=_run, proc: Path = Path("/proc")):
        self.run, self.proc = run, proc

    def boot_id(self) -> str | None:
        with suppress(OSError):
            return (self.proc / "sys/kernel/random/boot_id").read_text().strip() or None
        return None

    def uptime(self) -> float | None:
        with suppress(OSError, ValueError, IndexError):
            return float((self.proc / "uptime").read_text().split()[0])
        return None

    def clock_synced(self) -> bool | None:
        answer = self.run(["timedatectl", "show", "--property=NTPSynchronized", "--value"])
        return {"yes": True, "no": False}.get((answer or "").strip())

    def ended(self, before: str) -> tuple[str, str | None]:
        """("clean" | "not clean" | "not known", when that boot last wrote), from what the journal has of it."""
        boot = f"--boot={before.replace('-', '')}"
        printed = self.run(["journalctl", "--system", boot, f"--lines={_TAIL_LINES}",
                            "--output=json", "--no-pager", "--quiet"])
        rows = []
        for line in (printed or "").splitlines():
            with suppress(ValueError):
                row = json.loads(line)
                if isinstance(row, dict):
                    rows.append(row)
        if not rows:
            return "not known", None
        clean = False
        for row in rows:
            who, said = row.get("SYSLOG_IDENTIFIER"), row.get("MESSAGE")
            if who == "systemd-journald" and said == "Journal started":
                clean = False  # the journal service was restarted: that stop was not the computer's
            elif ((who == "systemd-journald" and said == "Journal stopped") or who == "systemd-shutdown"
                  or (row.get("_PID") == "1" and row.get("UNIT") in _SHUTDOWN_TARGETS
                      and str(said).startswith("Reached target"))):
                clean = True
        if not clean:
            # A stop that hangs and is cut off has none of those signs, and a log on a file system of its own can
            # lose its last lines. That a shutdown has begun is said at once: asked for by that message's ID in the
            # whole boot, and only of lines that root wrote.
            said = self.run(["journalctl", "--system", boot, f"MESSAGE_ID={_SHUTDOWN_BEGUN}", "_UID=0",
                             "--lines=1", "--output=json", "--no-pager", "--quiet"])
            clean = None if said is None else _SHUTDOWN_BEGUN in said  # None: not asked, so not answered
        last = str(rows[-1].get("__REALTIME_TIMESTAMP") or "")
        how = "not known" if clean is None else "clean" if clean else "not clean"
        return how, _iso(int(last) / 1e6) if last.isdigit() else None

    def between(self, before: str, current: str) -> int | None:
        """How many boots the journal holds between the two, or None when it does not hold both."""
        printed = self.run(["journalctl", "--list-boots", "--no-pager", "--quiet"])
        boots = re.findall(r"\b[0-9a-f]{32}\b", printed or "")
        try:
            return max(boots.index(current.replace("-", "")) - boots.index(before.replace("-", "")) - 1, 0)
        except ValueError:
            return None


class MacBoot:
    def __init__(self, run=_run, clock=time.time):
        self.run, self.clock = run, clock

    def boot_id(self) -> str | None:
        return (self.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]) or "").strip() or None

    def uptime(self) -> float | None:
        started = re.search(r"\{ sec = (\d+)", self.run(["/usr/sbin/sysctl", "-n", "kern.boottime"]) or "")
        return self.clock() - int(started.group(1)) if started else None

    def clock_synced(self) -> None:
        return None  # nothing here says so without asking for more rights

    def ended(self, before: str) -> tuple[str, None]:
        """Whether `last` has a shutdown between this start and the one before it."""
        printed = self.run(["/usr/bin/last", "reboot", "shutdown"]) or ""
        kinds = [words[0] for words in map(str.split, printed.splitlines())
                 if words and words[0] in ("reboot", "shutdown")]
        older = kinds[kinds.index("reboot") + 1:] if "reboot" in kinds else []
        if not older:
            return "not known", None
        return ("clean" if older[0] == "shutdown" else "not clean"), None

    def between(self, before: str, current: str) -> None:
        return None
