"""The ingest daemon — the socket front of emit_batch (Phase-2 plan §2).

Scope tripwire (operator ruling 2026-08-24): this process owns INGEST AND
NOTHING ELSE. It never schedules, never supervises, never acts on the world;
the Phase-4 local reads are a separate consumer. If a feature wants to "live in the
daemon", that want is the tripwire firing.

Transport can never change semantics: every request runs the SAME
emit_batch() the CLI runs — capture policy, raw-then-transformed validation,
spool-on-retryable, the full failure taxonomy. The daemon adds only (a) the
socket, (b) spool drains, periodic and one retry of each proof it spooled,
(c) its own lifecycle as kind=system events. emit_batch opens/closes the db
per batch (~1-2ms on WAL) — kept rather than optimized away, because reusing
the one write path IS the correctness argument.

Protocol (one request per connection, newline-delimited JSON):
  client sends:  {"events": [<EmitRequest>, ...]}\n
  daemon replies:{"ok": true,  "results": [{"event_id","status","detail"?}...]}\n
             or  {"ok": false, "code": "<taxonomy>", "error": "..."}\n
  codes mirror the CLI exits: bad_request/contract_violation -> 2,
  total_failure and capture_config (the host's capture.json is untrusted)
  -> 3, downgrade -> 4, internal -> 1. One deliberate
  exception: claudlobby/_runtime_scripts/plane-socket-client.py maps a DAEMON's `downgrade` to its
  transport-unavailable exit 5, because that refusal is about the answering
  process rather than the batch and the cold rung commits it (#1485).

A `downgrade` — the db is newer than the code THIS PROCESS loaded — is the one
condition the daemon cannot serve its way out of, and it answers by EXITING
(#1485). The daemon is long-lived on an editable install: a `git pull` swaps
the files and the running process keeps its old modules, so the moment a
migrating door stamps a newer `user_version` the daemon is stale by
definition and every subsequent emit is refused — 261 heartbeat samples
across 18 bots lost in ~15 minutes on the Mini, 2026-09-06, before a hand
restart. Exiting hands the problem to the supervisor that can actually solve
it (systemd `Restart=always` + `RestartSec=5`; launchd `KeepAlive` true, which
relaunches on ANY exit and throttles to ~10s). BOUNDED LOOP, deliberately: if
the install was NOT updated, the relaunched daemon reads the same newer db and
exits again, and the supervisor's throttle sets the cadence — a cheap
interpreter spawn every few seconds while the shim's cold rung records
everything.

WHERE THE LOOP IS VISIBLE is this file's own exit line and nothing else. A
process that refuses the db cannot write to it, so no plane row records the
exit; the composed host service keeps this stderr at
`<root>/state/plane-daemon.log` (launchd, appended) or in the journal
(systemd). `plane doctor` is NOT the diagnosis — a newer db makes it REFUSE
at 4 through `_guarded` before a single rung prints, so its schema rung
("user_version N (code supports M)") is unreachable in exactly this
condition; what an operator gets from a door is the `REFUSED — plane.db
user_version=N is newer than this code (supports <=M)` line that any
migrating door (`plane status`, `plane doctor`) prints, which names both
numbers.

Ack semantics are SYNCHRONOUS AND HONEST (plan §1): the reply is written only
after commit (or spool). An ack that precedes validation is a receipt that
isn't — the F9/F6 hazard class this program exists to close.

Trust posture (F22): same-user local trust. The 0700 state dir is the
enforced boundary; the peer-uid check here is defense-in-depth on the two
platforms that expose it (SO_PEERCRED / LOCAL_PEERCRED) and best-effort-open
elsewhere, honestly.
"""

from __future__ import annotations

import errno
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import time
from pathlib import Path
from typing import Optional

from .contracts import ContractViolation
from .db import connect, connect_ro, db_file, db_path
from .queue_names import may_hold_any_transmission
from .queue_paths import (STAGED_ORPHAN_AGE_S, scan_queue_dir, scan_spool, staged_dir,
                          staged_orphan, staged_payload)
from .capture_policy import CaptureConfigInvalid
from .identity import IdentityConflict
from .emit_api import emit_batch
from .writer import PlaneWriter
from .ids import ensure_host_uid
from .schema_state import preflight_schema, require_current_schema
from .migrations import SCHEMA_USER_VERSION, DowngradeError
from .spool import (DrainReport, QuarantineMove, SpoolWriteError, _mkdir_fsynced,
                    drain, move_to_quarantine)

# One line carries one batch; communications bodies cap at 16KiB each, so
# 4MiB bounds any sane batch while refusing a runaway/hostile writer.
MAX_REQUEST_BYTES = 4 * 1024 * 1024
# macOS caps sun_path at 104 bytes (Linux 108); refuse loudly rather than
# letting bind() truncate or fail obscurely.
MAX_SOCKET_PATH_BYTES = 100
DEFAULT_DRAIN_INTERVAL = 600.0
# One serve-loop replay tick of the staged queue (S5a-01). The loop is serial,
# so an unbounded replay of a returning backlog held accept(): live callers
# missed their deadline, staged and fed the backlog. A limited tick schedules
# the next one at once, after at most one accept poll.
STAGED_REPLAY_TICK_BATCHES = 200
STAGED_REPLAY_TICK_S = 0.5
# A batch that may hold a transmission is tried again this long after this
# daemon spooled it on a database error, once (#2446). Only the interval drain
# read the spool, every 10 minutes, and a receiver's proof in it held its
# message's receipt "pending" all that while. 30 s is this loop's own pause
# after a failed replay. Once, because a drain counts an attempt against each
# entry it cannot ingest, and at MAX_ATTEMPTS quarantines it. The retry spends
# one of those attempts, so under a fault that outlasts it a proof reaches the
# quarantine, which no receipt check reads, one interval drain sooner (#2460).
SPOOLED_PROOF_RETRY_S = 30.0


@dataclass
class ReplayReport:
    attempted: int = 0
    committed: int = 0
    duplicates: int = 0
    spooled: int = 0
    quarantined: int = 0
    lost: int = 0          # empty orphan stages counted in .emit-losses (#2164)
    limited: bool = False
    refused: tuple[str, ...] = ()
    error: str | None = None


def _serving_identity(root: Path) -> dict:
    """Capture the executing install once; a changed selector cannot relabel it."""
    from ..runtime_versions import runtime_declaration
    from ..runtime_admission import RuntimeIdentity

    result = {"probe_version": 1, "root": str(root.resolve()), "pid": os.getpid(),
              "release_id": None, "seal_sha256": None, "artifact_id": None,
              "cli": None, "source_revision": None, "installation": None, "runtime": runtime_declaration()}
    try:
        identity = RuntimeIdentity.current()
        if identity.installation is None or identity.installation.data_root != root.resolve():
            raise ValueError("daemon runtime belongs to another installation")
        result.update(cli=str(identity.cli), source_revision=identity.source_revision,
                      installation=str(identity.installation.directory))
    except (OSError, ValueError, RuntimeError):
        pass  # An unverified install may be diagnosed, never admitted for drain.
    return result



# A stage killed between its write and its rename leaves `.<event id>.tmp`,
# and until #1657's follow-up nothing read one: measured on the Pi, 21 in two
# days, none of their events on the plane, each written a few seconds before a
# counted 10 s reap (plane_emit_bounded kills a stage stuck in its fsync). The
# file is a finished batch with pre-minted ids, so it is replayed like a staged
# one, never deleted. Only once it is this old: a younger one may still be
# inside its stager's fsync, and every stager is reaped long before an hour.
# A stage reaped after creating the file but before writing it leaves it EMPTY
# (#2164): its batch never reached the disk, and the file is the only record of
# that. Once its writer is provably gone it is counted as a lost emit in
# .emit-losses and removed, never quarantined as a malformed batch. The age is
# STAGED_ORPHAN_AGE_S, kept in queue_paths so that `plane doctor` and the
# receipt check age the queue by the same number (#2086).

# The client names its temp `.<time_ns>-<lead event>[<tag>].batch.<pid>.tmp`,
# the tag saying which message its transmissions name (queue_names, #2430).
_ORPHAN_WRITER = re.compile(r"\.\d+-[^/]+\.batch\.(\d+)\.tmp")


def _never_written(f: Path, content: bytes) -> bool:
    """An aged orphan that provably never received its batch: it is empty, and
    the writer its name records is gone. Size 0 shows that no write completed;
    only a gone writer shows that none ever will, because the stager is a single
    process holding the file's only descriptor. A running pid (perhaps a reused
    one) or a name without a pid proves neither, and keeps today's handling."""
    if content:
        return False
    found = _ORPHAN_WRITER.fullmatch(f.name)
    if not found:
        return False
    pid = int(found.group(1))
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _orphaned_stages(entries: list) -> list:
    cutoff = time.time() - STAGED_ORPHAN_AGE_S
    out = []
    for p in entries:
        if staged_orphan(p):
            try:
                if p.stat().st_mtime < cutoff:
                    out.append(p)
            except OSError:
                pass    # renamed or removed since the listing: not an orphan
    return sorted(out)

# Process exit code for the stale-daemon exit (#1485). 4 rather than a fresh
# number: `downgrade -> 4` is already the taxonomy's, on the CLI's exits and
# in the wire protocol above, so the daemon's own exit says the same thing in
# the same word. Neither supervisor reads it — systemd `Restart=always` and
# launchd `KeepAlive` true relaunch on ANY exit — so its whole job is to be
# legible in a journal, and legible means matching the taxonomy it belongs to.
DOWNGRADE_EXIT_CODE = 4

# Where the composed launchd service parks this process's stdio, relative to
# <root>/state (composer._write_service_units writes it; a unit test pins the
# two against each other). Named HERE because the exit line has to tell an
# operator where to look, and the exit line is the only record there is.
DAEMON_LOG_NAME = "plane-daemon.log"


class PlaneDowngradeExit(DowngradeError):
    """Raised out of serve() to END the process on a stale daemon (#1485).

    A DowngradeError subclass so it can never be laundered into exit 1: the
    CLI's `_guarded` already maps DowngradeError to 4, so even a path that
    forgets to catch this specifically still exits in the taxonomy.
    `cmd_plane_serve` catches it by name only to keep the disclosure to the
    ONE line the daemon already printed."""


class DaemonAlreadyRunning(RuntimeError):
    """Another daemon owns this socket (holds its lifetime lock, or a live
    listener answered on the path) — exactly one instance per socket."""


class SocketPathTooLong(RuntimeError):
    pass


class SocketOverrideInvalid(RuntimeError):
    """--socket names a parent the daemon will not create or chmod: it only
    provisions its OWN default dir (state/plane) — mutating an arbitrary
    supplied directory to 0700 is not the daemon's to do."""


def socket_path(root: Path) -> Path:
    p = db_path(Path(root)).parent / "ingest.sock"   # 0700 dir, beside the db
    return p


def lock_path(sock_path: Path) -> Path:
    """The daemon's lifetime flock, beside its socket (`_acquire_lock`). Its
    holder IS the running daemon, which is how `plane doctor` tells the plane's
    own writer from a reader holding the WAL (#1905)."""
    return sock_path.with_name(sock_path.name + ".lock")


def _check_sun_path(path: Path) -> None:
    if len(str(path).encode()) > MAX_SOCKET_PATH_BYTES:
        raise SocketPathTooLong(
            f"socket path exceeds {MAX_SOCKET_PATH_BYTES} bytes (sun_path"
            f" limit): {path} — pass a shorter --socket"
        )


def _peer_uid(conn: socket.socket) -> Optional[int]:
    """Best-effort peer uid. None = platform gives us nothing; the 0700
    directory remains the enforced boundary (F22)."""
    try:
        if sys.platform.startswith("linux"):
            data = conn.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _pid, uid, _gid = struct.unpack("3i", data)
            return uid
        if sys.platform == "darwin":
            # struct xucred: u32 version, u32 uid, i16 ngroups, gid_t[16]
            data = conn.getsockopt(0, 0x0001, 4 + 4 + 4 + 16 * 4)
            _version, uid = struct.unpack_from("II", data)
            return uid
    except OSError:
        return None
    return None


def _probe_live(path: Path) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _probe_reply(path: Path, timeout: float = 2.0, *, request: dict | None = None) -> dict | None:
    """TYPED handshake (#1372 review F15 + re-verify residuals): connect-
    succeeds proves only that SOMETHING listens. Send an empty request and
    require the daemon's own bad_request verdict shape back — where the reply
    must be a JSON OBJECT (a `[]` reply crashed doctor on AttributeError),
    the read is bounded by a TOTAL deadline (a trickle listener exceeded the
    per-op timeout indefinitely), and the buffer is size-capped."""
    return _probe_exchange(path, timeout, request=request)[0]


def _probe_exchange(path: Path, timeout: float, *,
                    request: dict | None = None) -> tuple[dict | None, str]:
    """`_probe_reply`, saying what a missing reply was (#2086): (reply,
    "replied"), or None with "absent" (no socket file), "refused" (nothing
    listens on it), "unanswered" (a listener, but no reply within `timeout`,
    or a backlog too full to connect), "unreachable" (another connect error)
    or "invalid" (no whole JSON object came back)."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + timeout
    try:
        probe.settimeout(timeout)
        try:
            probe.connect(str(path))
        except FileNotFoundError:
            return None, "absent"
        except ConnectionRefusedError:
            return None, "refused"
        except (BlockingIOError, TimeoutError):
            return None, "unanswered"   # Linux: EAGAIN is a full backlog, so a listener
        except OSError:
            return None, "unreachable"
        probe.sendall(b"\n" if request is None else json.dumps(request).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "unanswered"
            if len(buf) > 65536:
                return None, "invalid"
            probe.settimeout(remaining)
            chunk = probe.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 65536:
                return None, "invalid"
        reply = json.loads(buf)
        if not isinstance(reply, dict):
            return None, "invalid"
        return reply, "replied"
    except TimeoutError:
        return None, "unanswered"
    except (OSError, ValueError):
        return None, "invalid"
    finally:
        probe.close()


def probe_daemon_state(path: Path, timeout: float = 2.0) -> str:
    """The empty-request handshake, for a reader that must not call a slow
    daemon down (#2086): "serving" (the daemon's own answer came in time),
    "unanswered" (something listens, but gave no answer within `timeout`: slow
    or stuck, since a stopped daemon refuses the connection), "down" (no socket
    file, or nothing listens on it, which includes a path longer than the daemon
    will bind), "unreachable" (the connect failed another way) or "invalid" (an
    answer that is not the daemon's)."""
    if len(str(path).encode()) > MAX_SOCKET_PATH_BYTES:
        return "down"   # _check_sun_path: no daemon ever listens on a longer path
    reply, outcome = _probe_exchange(path, timeout)
    if outcome == "replied":
        return ("serving" if reply.get("ok") is False and reply.get("code") == "bad_request"
                else "invalid")
    return "down" if outcome in ("absent", "refused") else outcome


def probe_daemon(path: Path, timeout: float = 2.0) -> bool:
    """Preserve the native/doctor boolean empty-request handshake."""
    reply = _probe_reply(path, timeout)
    return bool(reply and reply.get("ok") is False and reply.get("code") == "bad_request")


def probe_daemon_info(path: Path, timeout: float = 2.0) -> dict | None:
    reply = _probe_reply(path, timeout)
    info = reply.get("serving") if reply else None
    return info if (reply and reply.get("ok") is False and reply.get("code") == "bad_request"
                    and isinstance(info, dict) and info.get("probe_version") == 1
                    and set(info) == {"probe_version", "root", "pid", "release_id", "seal_sha256",
                                     "artifact_id", "cli", "source_revision", "installation", "runtime", "sql_schema", "schema_state"}) else None


def drain_daemon(path: Path, *, expected: dict, approved: dict,
                 max_batches: int = 100, timeout: float = 5.0) -> dict | None:
    """Private activation control. A missing/timed-out reply means UNKNOWN work,
    never an empty queue or permission to switch writers. No automatic retry.
    """
    return _probe_reply(path, timeout + 6.0, request={"control": "drain-v1", "expected": expected,
                        "approved": approved, "max_batches": max_batches, "timeout": timeout})


def _recv_line(conn: socket.socket, timeout: float = 5.0) -> bytes:
    # TOTAL deadline, not per-recv (gauntlet round, probed): with only the
    # caller's settimeout(5.0), a client trickling 1 byte per <5s never trips
    # any single recv and holds the SERIAL serve loop indefinitely — measured
    # 19.5s starvation of a healthy client at 1 byte/4s, unbounded in general.
    # Same F5 hole the client and probe_daemon already closed, server-side.
    deadline = time.monotonic() + timeout
    chunks = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("read deadline exceeded (trickling client?)")
        conn.settimeout(remaining)
        chunk = conn.recv(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise ValueError(f"request exceeds {MAX_REQUEST_BYTES} bytes")
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks)


class PlaneDaemon:
    def __init__(
        self,
        root: Path,
        *,
        socket_override: Optional[Path] = None,
        drain_interval: float = DEFAULT_DRAIN_INTERVAL,
    ):
        self.root = Path(root)
        self._is_default_socket = socket_override is None
        self.sock_path = Path(socket_override) if socket_override else socket_path(self.root)
        self.drain_interval = drain_interval
        # #1693 arm D: ONE held write connection instead of connect+close per
        # batch. The per-batch close was running a TRUNCATE checkpoint every
        # time, which otis measured as essentially all of this daemon's service
        # time. Held and synchronous=FULL, so the commit fsyncs and the
        # checkpoint becomes WAL-size management on a cadence.
        self.writer = PlaneWriter(self.root)
        self._stop = False
        self._listener: Optional[socket.socket] = None
        self._last_drain = 0.0
        self._next_replay = 0.0
        self._pending_quarantine: tuple[QuarantineMove, str] | None = None
        self._own_uid = os.geteuid()
        self._lock_fd: Optional[int] = None
        self._sock_stat: Optional[tuple[int, int]] = None
        self._downgrading = False
        self._serving = _serving_identity(self.root)
        self._controlled_drain = False
        # Spooled batches that may hold a transmission: name -> (the sha256 of
        # the entry as written, when its one retry is due) (#2446).
        self._spooled_proofs: dict[str, tuple[str, float]] = {}

    def serving_info(self) -> dict:
        result = {**json.loads(json.dumps(self._serving)), "sql_schema": None, "schema_state": "unavailable"}
        try:
            conn = connect_ro(db_file(self.root), timeout=0.2)
            try:
                result.update(sql_schema=conn.execute("PRAGMA user_version").fetchone()[0], schema_state="read")
            finally:
                conn.close()
        except (OSError, sqlite3.Error):
            pass
        return result

    def drain_pending(self, *, expected: dict, approved: dict,
                      max_batches: int = 100, timeout: float = 5.0) -> dict:
        """Caller MUST hold runtime EX and have quiesced producers/sessions.
        Restart admission must be fenced before entering this per-process mode.
        Limits stop starting batches, not an in-flight atomic commit/fsync.
        Remaining/quarantined names need the coordinator's existing conditional
        classification and reviewed decision; this is not a cutover-safe verdict.
        """
        serving = self.serving_info()
        if (not serving["source_revision"] or not serving["installation"]
                or serving["release_id"] is not None or serving["seal_sha256"] is not None
                or expected != serving or serving["sql_schema"] != SCHEMA_USER_VERSION):
            return {"ok": False, "code": "release_mismatch", "serving": serving}
        if (type(max_batches) is not int or not 1 <= max_batches <= 1000
                or type(timeout) not in (int, float) or not 0 < timeout <= 30
                or not isinstance(approved, dict) or set(approved) != {"spool", "staged"}):
            raise ValueError("invalid drain bounds or approval sets")
        for queue, suffix in (("spool", ".json"), ("staged", ".batch")):
            if not isinstance(approved[queue], dict) or any(
                not isinstance(name, str) or Path(name).name != name or not name.endswith(suffix)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                for name, digest in approved[queue].items()):
                raise ValueError("invalid reviewed queue filename/digest")
        # A moved automatic batch is no longer in the review inventory, and
        # an orphan's .tmp name is never approvable. Let automatic replay
        # finish its outstanding sync before promising a controlled freeze.
        if not self._controlled_drain and self._pending_quarantine is not None:
            return {"ok": False, "code": "quarantine_sync_pending",
                    "serving": serving, "controlled_drain": False}
        self._controlled_drain = True
        deadline = time.monotonic() + timeout
        reports = {}
        try:
            preflight_schema(self.root)
            spool = DrainReport()
            if approved["spool"]:
                conn = connect(db_file(self.root))
                try:
                    require_current_schema(conn)
                    host = ensure_host_uid(self.root / "state")
                    spool = drain(self.root, conn, host, approved=approved["spool"],
                                  max_batches=max_batches, deadline=deadline)
                finally:
                    conn.close()
            reports["spool"] = asdict(spool)
            reports["spool"]["committed"] = reports["spool"].pop("ingested")
            reports["staged"] = asdict(self._replay_staged(
                approved=approved["staged"], max_batches=max(0, max_batches - spool.attempted),
                deadline=deadline) if approved["staged"] or self._pending_quarantine else ReplayReport())
        except DowngradeError:
            raise
        except Exception as exc:  # Partial work cannot be declared zero or rolled back here.
            reports["error"] = type(exc).__name__
        from ..source_state import SOURCE_UNREADABLE
        spool_state = scan_spool(self.root)
        staged_state, entries = scan_queue_dir(staged_dir(self.root))
        retained = {"spool": None if spool_state.spool_state == "unreadable" else
                    [p.name for p in spool_state.pending],
                    "inflight": None if spool_state.spool_state == "unreadable" else
                    [p.name for p in spool_state.inflight],
                    "quarantine": None if spool_state.quarantine_state == "unreadable" else
                    [p.name for p in spool_state.quarantined],
                    "staged": None if staged_state.state == SOURCE_UNREADABLE else
                    sorted(p.name for p in entries if staged_payload(p))}
        for queue in ("spool", "staged"):
            if queue in reports:
                reports[queue]["remaining"] = None if retained[queue] is None else len(retained[queue])
        return {"ok": "error" not in reports and self._pending_quarantine is None
                and all(v is not None for v in retained.values())
                and not reports.get("staged", {}).get("error")
                and not any(reports.get(q, {}).get("refused") for q in ("spool", "staged")), "serving": serving,
                "controlled_drain": True, "counts_unit": "batches", "reports": reports,
                "retained": retained, "conditional_resolution": "requires_coordinator_inventory"}

    # -- the stale-daemon exit (#1485) ---------------------------------------
    def _downgrade_exit(self, exc: BaseException) -> "PlaneDowngradeExit":
        """ONE line, then unwind. Never sys.exit() here: the serve loop's
        finally still has to unlink the socket and drop the lifetime lock, and
        a SystemExit raised from inside a request handler would skip a `plane
        serve` caller's own cleanup. The exception carries the exit out."""
        self._downgrading = True
        # ONE "supports <=N": every DowngradeError that reaches here already
        # carries it — migrate()'s does, and the startup check below words its
        # own identically on purpose — so appending a second clause printed
        # the same fact twice in the line an operator reads under pressure.
        print(
            f"plane-daemon: {exc} — exiting so the supervisor relaunches me on"
            f" the current install. This line is the whole record: a process"
            f" that refuses the db cannot write to it, so nothing lands on the"
            f" plane; the composed host service keeps my stderr at"
            f" {self.root}/state/{DAEMON_LOG_NAME} (launchd) or in the journal"
            f" (systemd), where a relaunch loop shows as this line repeating.",
            file=sys.stderr,
        )
        return PlaneDowngradeExit(str(exc))

    def _emit_system(self, event: str, data: Optional[dict] = None) -> None:
        try:
            host = ensure_host_uid(self.root / "state")
            emit_batch(self.root, [{
                "event_type": "system",
                "emitter": "plane-daemon",
                "payload": {
                    "event": event,
                    "subject_kind": "host",
                    "subject_uid": host,
                    **({"data": data} if data else {}),
                },
            }])
        except Exception as exc:  # noqa: BLE001 — disclosed, never fatal
            print(f"plane-daemon: lifecycle emit failed ({event}): {exc}",
                  file=sys.stderr)

    def _optimize(self) -> None:
        """PRAGMA optimize on the write path (gauntlet, measured 48x): the
        read-only view cannot ANALYZE, and without planner stats the
        channel's IN-queries degrade to whole-kind-slice scans as the db
        grows. Runs at startup and each interval drain — ~ms, idempotent."""
        try:
            preflight_schema(self.root)
            conn = connect(db_file(self.root))
            try:
                require_current_schema(conn)
                conn.execute("PRAGMA optimize")
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            # OSError too (#1485 fold): db_path() mkdirs, so a root whose
            # state/ is a regular file raises NotADirectoryError here — an
            # uncaught one killed the daemon at startup one line after the
            # drain had disclosed the very same fault and carried on.
            print(f"plane-daemon: optimize skipped: {exc}", file=sys.stderr)

    def _drain_spool(self, *, reason: str, approved: dict[str, str] | None = None) -> None:
        # Deadline advances at ATTEMPT, not success: stamping only on success
        # made a broken db retry once per accept-timeout tick (~1s) forever,
        # ignoring the configured interval. A drain of named entries
        # (`approved`) is not the interval's, and leaves its deadline alone.
        if approved is None:
            self._last_drain = time.monotonic()
        try:
            preflight_schema(self.root)
            conn = connect(db_file(self.root))
            try:
                require_current_schema(conn)
                host = ensure_host_uid(self.root / "state")
                report = drain(self.root, conn, host,
                               **({"approved": approved} if approved is not None else {}))
            finally:
                conn.close()
        except DowngradeError as exc:
            # The drain is the detector on a QUIET daemon: with no traffic,
            # _handle never runs, and a daemon that went stale hours ago would
            # otherwise sit there answering nothing until the next emit.
            raise self._downgrade_exit(exc) from None
        except Exception as exc:  # noqa: BLE001 — a broken drain is disclosed,
            # the serve loop survives; poison entries quarantine INSIDE drain.
            print(f"plane-daemon: spool drain failed ({reason}): {exc}",
                  file=sys.stderr)
            return
        if report.ingested or report.duplicates or report.quarantined:
            self._emit_system("spool_drain_completed", {
                "reason": reason,
                "ingested": report.ingested,
                "duplicates": report.duplicates,
                "quarantined": report.quarantined,
                "remaining": report.remaining,
            })

    def _note_spooled(self, outcomes) -> None:
        """Mark each batch emit_batch spooled that may hold a transmission for
        one retry SPOOLED_PROOF_RETRY_S from now (#2446), by its name and the
        sha256 of the entry as written. An attempt rewrites the entry, so the
        retry passes over one an interval drain has tried since. Other work
        waits for the interval drain."""
        due = time.monotonic() + SPOOLED_PROOF_RETRY_S
        for detail in {o.detail for o in outcomes if o.status == "spooled" and o.detail}:
            entry = Path(detail)
            if not may_hold_any_transmission(entry.name):
                continue
            try:
                self._spooled_proofs[entry.name] = (hashlib.sha256(entry.read_bytes()).hexdigest(), due)
            except OSError:
                pass        # drained or claimed since: the interval drain reads what is left

    def _retry_spooled_proofs(self) -> None:
        """The one retry of each spooled batch noted above whose time is due."""
        now = time.monotonic()
        due = {name: digest for name, (digest, at) in self._spooled_proofs.items() if at <= now}
        if due:
            for name in due:
                del self._spooled_proofs[name]
            self._drain_spool(reason="spooled proof", approved=due)

    def _count_lost_stage(self, f: Path) -> bool:
        """Record an empty orphan stage as a lost emit, then remove it (#2164).
        One `.emit-losses` row in the client's format (`<epoch> stage_empty -
        <file>`), which `plane doctor` reports as an emit NOT recorded. The row
        is written first: when it cannot be, this returns False and the file is
        quarantined as before, so the only record of the loss is never dropped."""
        row = f"{int(time.time())}\tstage_empty\t-\t{f.name}\n"
        try:
            with open(staged_dir(self.root).parent / ".emit-losses", "a", encoding="utf-8") as losses:
                losses.write(row)
        except OSError as exc:
            print(f"plane-daemon: could not count lost stage {f.name} ({type(exc).__name__}); "
                  "quarantining it", file=sys.stderr)
            return False
        try:
            f.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"plane-daemon: counted lost stage {f.name} but could not remove it "
                  f"({type(exc).__name__}); a later tick may count it again", file=sys.stderr)
        print(f"plane-daemon: counted lost stage {f.name}: empty past the hour with its "
              "writer gone (stage_empty in .emit-losses)", file=sys.stderr)
        return True

    def _replay_staged(self, *, approved: dict[str, str] | None = None,
                       max_batches: int | None = None, deadline: float | None = None) -> ReplayReport:
        """Batches the shim STAGED when the socket missed, instead of spawning
        the cold CLI (#1657). The client already applied the capture policy
        (S5a-04); each still goes through emit_batch exactly as a socket
        request does (capture, validation, idempotency on the pre-minted ids).
        Never through drain(), which ingests spool entries as-is. The serve
        loop bounds each tick; a controlled drain passes its own bounds."""
        self._next_replay = time.monotonic() + 1.0
        report = ReplayReport()

        def pause(exc: Exception) -> ReplayReport:
            self._next_replay = time.monotonic() + 30.0
            report.error = type(exc).__name__
            return report

        # Once renamed, the entry is absent from staged/. Finish its directory
        # syncs before accepting more staged work. Never move or ingest it twice.
        if self._pending_quarantine is not None:
            move, digest = self._pending_quarantine
            name = move.source.name
            if approved is not None and approved.get(name) != digest:
                report.refused = (name,)
                return report
            if max_batches == 0 or (deadline is not None and time.monotonic() >= deadline):
                report.limited = True
                return report
            report.attempted += 1
            try:
                if not move.matches(digest):
                    raise OSError("quarantine evidence missing or changed before sync")
                move.sync()
            except OSError as exc:
                print(f"plane-daemon: staged quarantine sync failed ({name}): "
                      f"{type(exc).__name__}", file=sys.stderr)
                return pause(exc)
            self._pending_quarantine = None
            report.quarantined += 1
            if approved is not None:
                approved = {k: v for k, v in approved.items() if k != name}

        sd = staged_dir(self.root)
        try:
            if not sd.is_dir():
                _mkdir_fsynced(sd, 0o700)   # the handshake the client stages on
            entries = list(sd.iterdir())
            # A batch that may hold a transmission goes first, oldest first among
            # them (#2430). Under load nearly every hook emit stages, and a
            # receiver's proof waited behind every tool call staged before it,
            # while its receipt read "unavailable". The rest follow in order.
            batches = sorted((p for p in entries if p.name.endswith(".batch")),
                             key=lambda p: (not may_hold_any_transmission(p.name), p.name))
            batches += _orphaned_stages(entries)
        except OSError as exc:
            report.error = type(exc).__name__
            return report                   # a broken root: the queue is kept for a later tick
        if approved is not None:
            report.refused = tuple(sorted(set(approved) - {f.name for f in batches}))
        for f in batches:
            if approved is not None and f.name not in approved:
                continue
            if (max_batches is not None and report.attempted >= max_batches
                    or deadline is not None and time.monotonic() >= deadline):
                report.limited = True
                break
            report.attempted += 1
            try:
                content = f.read_bytes()
                if approved is not None and hashlib.sha256(content).hexdigest() != approved[f.name]:
                    report.refused += (f.name,)
                    continue
                if f.name.endswith(".tmp") and _never_written(f, content) and self._count_lost_stage(f):
                    report.lost += 1
                    continue
                events = json.loads(content)["events"]
                if not isinstance(events, list) or not events:
                    raise ValueError("staged events must be a non-empty list")
                # As on the socket, check the entire batch before emit_batch
                # reads event fields to select the capture policy (#1657).
                if not all(isinstance(event, dict) for event in events):
                    raise ValueError("staged events must be JSON objects")
                outcomes = emit_batch(self.root, events,
                                      conn_factory=self.writer.connection,
                                      **({"require_commit": True} if approved is not None else {}))
            except DowngradeError as exc:
                raise self._downgrade_exit(exc) from None
            except (CaptureConfigInvalid, IdentityConflict) as exc:
                # capture.json is an environment fault, never this batch's
                # (S5a-04): keep the file for a later tick, as a storage fault
                # is kept. Quarantine would strand it where nothing replays.
                # Generic text: the parser's message can quote the file.
                fault = ("state/plane/capture.json is unreadable or invalid"
                         if isinstance(exc, CaptureConfigInvalid) else
                         "identity parent conflicts with the existing registry")
                print(f"plane-daemon: staged replay paused ({f.name}): {fault} — "
                      "batches kept until it is fixed", file=sys.stderr)
                return pause(exc)
            except (ValueError, KeyError, TypeError) as exc:  # ContractViolation is a ValueError
                why = "contract violation" if isinstance(exc, ContractViolation) else "malformed batch"
                # lstrip: an orphan's name is a dotfile, which a listing hides
                moved = None
                try:
                    moved = move_to_quarantine(self.root, f, f"{why} on replay: {exc}",
                                               as_name=f.stem.lstrip(".") + ".json")
                    moved.sync()
                except OSError as storage_error:
                    if moved is not None:
                        self._pending_quarantine = (moved, hashlib.sha256(content).hexdigest())
                    print(f"plane-daemon: staged quarantine failed ({f.name}): "
                          f"{type(storage_error).__name__}", file=sys.stderr)
                    return pause(storage_error)
                report.quarantined += 1
                continue
            except Exception as exc:  # noqa: BLE001 — disclosed; kept for a later tick
                print(f"plane-daemon: staged replay failed ({f.name}): {exc}",
                      file=sys.stderr)
                return pause(exc)
            if any(o.status == "spooled" for o in outcomes):
                report.spooled += 1
                self._note_spooled(outcomes)
            elif all(o.status == "duplicate" for o in outcomes):
                report.duplicates += 1
            else:
                report.committed += 1
            self.writer.after_batch()
            f.unlink(missing_ok=True)       # an orphan's stager may have renamed it after all
        return report

    # -- request handling ---------------------------------------------------
    def _handle(self, conn: socket.socket) -> bool:
        """Answer one request. True when a batch was committed: serve() then
        runs the checkpoint cadence, once this connection is closed (#1693)."""
        peer = _peer_uid(conn)
        if peer is not None and peer != self._own_uid:
            self._reply(conn, {"ok": False, "code": "forbidden",
                               "error": f"peer uid {peer} != {self._own_uid}"})
            return False
        try:
            raw = _recv_line(conn)
        except ValueError as exc:
            self._reply(conn, {"ok": False, "code": "bad_request", "error": str(exc)})
            return False
        if not raw.strip():
            self._reply(conn, {"ok": False, "code": "bad_request",
                               "error": "empty request", "serving": self.serving_info()})
            return False
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("control") == "drain-v1":
                if set(parsed) != {"control", "expected", "approved", "max_batches", "timeout"}:
                    raise ValueError("invalid drain control fields")
                try:
                    report = self.drain_pending(**{k: v for k, v in parsed.items() if k != "control"})
                except DowngradeError as exc:
                    self._reply(conn, {"ok": False, "code": "downgrade", "error": "drain schema changed"})
                    if self._downgrading:
                        raise
                    raise self._downgrade_exit(exc) from None
                self._reply(conn, report)
                return False
            events = parsed["events"]
            assert isinstance(events, list) and events
            assert all(isinstance(e, dict) for e in events)
        except (ValueError, KeyError, TypeError, AssertionError) as exc:
            self._reply(conn, {"ok": False, "code": "bad_request",
                               "error": f"expected {{\"events\": [...]}}: {exc}"})
            return False
        try:
            # The connection is BORROWED, never closed here: `writer` owns its
            # lifecycle, reconnects it if the db was replaced underneath, and
            # runs the checkpoint cadence. `connection()` performs the identity
            # check before handing it over, so a replaced db is caught BEFORE a
            # batch is written into an unlinked inode rather than after.
            outcomes = emit_batch(self.root, events,
                                  conn_factory=self.writer.connection)
        except CaptureConfigInvalid:
            # The host's policy file, not this batch, is broken (S5a-04). The
            # client reports it as a counted loss, never a caller-bug verdict.
            # Generic text: the parser's message can quote the file's contents.
            self._reply(conn, {"ok": False, "code": "capture_config",
                               "error": "state/plane/capture.json is unreadable or invalid"})
            return False
        except ContractViolation as exc:
            errors = getattr(exc, "errors", None)
            self._reply(conn, {"ok": False, "code": "contract_violation",
                               "error": str(errors[0] if errors else exc)})
            return False
        except SpoolWriteError as exc:
            self._reply(conn, {"ok": False, "code": "total_failure", "error": str(exc)})
            return False
        except DowngradeError as exc:
            # ANSWER FIRST, then die. The client needs the typed `downgrade`
            # code to disclose the real condition — dying mid-request would
            # give it a bare transport failure, which falls to the cold rung
            # too but names the socket instead of the stale daemon. sendall()
            # has handed the bytes to the kernel by the time we unwind, and a
            # unix socket delivers what was written before close.
            self._reply(conn, {"ok": False, "code": "downgrade", "error": str(exc)})
            raise self._downgrade_exit(exc) from None
        except Exception as exc:  # noqa: BLE001 — mirror the CLI's loud exit 1:
            # the CALLER gets a typed refusal; the traceback goes to our stderr.
            import traceback

            traceback.print_exc()
            self._reply(conn, {"ok": False, "code": "internal", "error": str(exc)})
            return False
        self._reply(conn, {
            "ok": True,
            "results": [
                {"event_id": o.event_id, "status": o.status,
                 **({"detail": o.detail} if o.detail else {})}
                for o in outcomes
            ],
        })
        self._note_spooled(outcomes)
        return True

    @staticmethod
    def _reply(conn: socket.socket, obj: dict) -> None:
        try:
            conn.sendall(json.dumps(obj, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass  # client went away; the commit (if any) stands — replay is idempotent

    # -- serve loop -----------------------------------------------------------
    def _acquire_lock(self) -> None:
        """Lifetime flock beside the socket — THE single-instance mechanism.
        The old probe→unlink→bind sequence was a TOCTOU window: two daemons
        racing it both bound hidden sockets, last rename owned the path, the
        loser served an orphaned inode, and the loser's shutdown unlink
        DELETED the winner's socket (a reachable-looking daemon nobody can
        reach). The lock is held (fd open) for the daemon's life and released
        by the kernel on any death, so a crashed holder never wedges the
        next start."""
        lock = lock_path(self.sock_path)
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DaemonAlreadyRunning(
                f"another plane daemon holds {lock}"
            ) from None
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _bind(self) -> socket.socket:
        _check_sun_path(self.sock_path)
        if self._is_default_socket:
            # db_path() has already provisioned state/plane at 0700; this is
            # the one directory the daemon owns.
            self.sock_path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(self.sock_path.parent, 0o700)
        elif not self.sock_path.parent.is_dir():
            # An override parent is the OPERATOR'S directory: never created,
            # never chmodded (a 0755 dir silently became 0700 before this).
            raise SocketOverrideInvalid(
                f"--socket parent does not exist: {self.sock_path.parent}"
            )
        self._acquire_lock()
        try:
            if self.sock_path.exists():
                if _probe_live(self.sock_path):
                    # We hold the lock, so no daemon owns this path — a live
                    # listener here is a foreign squatter, not ours to unlink.
                    raise DaemonAlreadyRunning(
                        f"a live listener is squatting {self.sock_path}"
                        " (it does not hold the daemon lock)"
                    )
                self.sock_path.unlink()   # stale socket from a dead daemon
            # Bind on a hidden name and rename into place only AFTER
            # listen(): between bind() and listen() the file exists but
            # connect() gets ECONNREFUSED, so exposing the public path first
            # hands every prober a refused-connection window. A unix socket
            # is its inode — the rename preserves the listener. The hidden
            # name is MINIMAL (".s" + 8 hex): a verbose suffix pushed a
            # public path that FIT sun_path over the limit on macOS's deep
            # TMPDIR roots, refusing serve on exactly the roots the public
            # check had approved (uniqueness: urandom + the exclusive lock
            # already held above).
            tmp = self.sock_path.with_name(f".s{os.urandom(4).hex()}")
            _check_sun_path(tmp)
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(tmp))
                os.chmod(tmp, 0o600)
                listener.listen(64)
                # The identity is read from the hidden name, before the rename
                # publishes it. Read back from the public path, it would be
                # whatever sits there at that instant: a replacement landing
                # between the rename and the read was recorded as ours and
                # deleted at shutdown. The rename keeps the inode.
                st = os.stat(tmp)
                os.replace(tmp, self.sock_path)
                self._sock_stat = (st.st_dev, st.st_ino)
            except BaseException:
                listener.close()
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
        except BaseException:
            self._release_lock()
            raise
        listener.settimeout(1.0)      # poll granularity for stop/drain
        return listener

    def _unlink_owned_socket(self) -> None:
        """Remove the public socket ONLY if it is still the inode we renamed
        in — a replacement (however it got there) is someone else's file."""
        if self._sock_stat is None:
            return
        try:
            st = os.stat(self.sock_path)
            if (st.st_dev, st.st_ino) == self._sock_stat:
                self.sock_path.unlink()
        except OSError:
            pass

    def stop(self, *_args) -> None:
        self._stop = True

    def serve(self, *, install_signals: bool = True) -> None:
        """Serial accept loop (plan §2): SQLite is a single writer, so the
        per-connection batch is the concurrency unit and the kernel's listen
        backlog is the queue.

        Raises PlaneDowngradeExit (exit 4) when the db is newer than this
        code — at startup, on the first request that hits it, or at an
        interval drain, whichever comes first (#1485)."""
        self._listener = self._bind()
        if install_signals:
            signal.signal(signal.SIGTERM, self.stop)
            signal.signal(signal.SIGINT, self.stop)
        print(f"plane-daemon: serving on {self.sock_path}", file=sys.stderr)
        startup_admitted = False
        try:
            # Refuse unapplied/newer schema before receipts, host identity,
            # optimization or replay. Bind still wins earlier refusal ordering;
            # this read-only check never initializes or advances the database.
            try:
                preflight_schema(self.root)
            except DowngradeError as exc:
                raise self._downgrade_exit(exc) from None
            startup_admitted = True
            self._emit_system("daemon_started")
            self._drain_spool(reason="startup")
            self._optimize()
            while not self._stop:
                if not self._controlled_drain and time.monotonic() - self._last_drain >= self.drain_interval:
                    self._drain_spool(reason="interval")
                    self._optimize()
                if not self._controlled_drain and self._spooled_proofs:
                    self._retry_spooled_proofs()
                if not self._controlled_drain and time.monotonic() >= self._next_replay:
                    tick = self._replay_staged(
                        max_batches=STAGED_REPLAY_TICK_BATCHES,
                        deadline=time.monotonic() + STAGED_REPLAY_TICK_S)
                    if tick.limited:
                        self._next_replay = 0.0     # continue after one accept poll
                try:
                    conn, _ = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError as exc:
                    if exc.errno == errno.EBADF or self._stop:
                        break
                    raise
                committed = False
                try:
                    # 5s, not 30: the loop is serial, so one stalled client
                    # holds every healthy one for the whole read deadline —
                    # a partial-sender costs the fleet 5s of ingest, not 30.
                    # This settimeout bounds only accept-to-first-recv; the
                    # TOTAL read bound lives in _recv_line (trickle defense).
                    conn.settimeout(5.0)
                    committed = self._handle(conn)
                except OSError as exc:
                    # A slow/vanished/hostile CLIENT (read timeout, reset) is
                    # that connection's problem, never the daemon's: one bad
                    # peer must not kill the recorder for every good one.
                    print(f"plane-daemon: connection dropped: {exc}",
                          file=sys.stderr)
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                if committed:
                    # AFTER the reply AND the close (#1693). The cadence must
                    # never be what a caller waits on for its acknowledgment,
                    # and it was: `_handle` ran it before replying, and every
                    # wedge arm measured on 2026-09-26 was this checkpoint
                    # inside a request. Nor may it turn an already-committed
                    # batch into a failure: `after_batch` swallows a checkpoint
                    # error, since the commit has already fsync'd those rows.
                    self.writer.after_batch()
        finally:
            if startup_admitted and not self._downgrading:
                # A stopping receipt cannot commit against a db this process
                # refuses — attempting it only prints a second, confusing
                # "lifecycle emit failed" line under the one that matters.
                self._emit_system("daemon_stopping")
            # Close the held connection LAST, after the stopping receipt has
            # had its chance to use it, and checkpoint on the way out so the
            # next start does not inherit a large WAL to replay.
            try:
                self.writer.close()
            except Exception:                              # noqa: BLE001
                pass
            try:
                self._listener.close()
            except OSError:
                pass
            self._unlink_owned_socket()
            self._release_lock()


def send_batch(sock_path: Path, events: list[dict], *, timeout: float = 30.0) -> dict:
    """One client round trip — the daemon tests' and any Python caller's door.
    Raises OSError when the socket is absent/refused (the shim's fallback
    signal); returns the parsed response dict otherwise."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(sock_path))
        client.sendall(json.dumps({"events": events}, ensure_ascii=False).encode() + b"\n")
        try:
            client.shutdown(socket.SHUT_WR)
        except OSError:
            pass  # daemon may have replied+closed already (fast verdicts) —
            # ENOTCONN here is benign, it reads to the newline regardless
        buf = b""
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            buf += chunk
            if b"\n" in buf:
                break
        return json.loads(buf)
    finally:
        client.close()
