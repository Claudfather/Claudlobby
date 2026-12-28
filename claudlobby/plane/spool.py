"""Filesystem spool — the valve that must not depend on the db it protects
(design v2 §10). Plain JSON files, atomic tmp+rename, drained by plane
status/doctor or any caller; deletion only after committed ingest; poison
records quarantined with their reason, never silently dropped, never
retried forever.

Concurrency: a drainer CLAIMS an entry by renaming it to a per-pid inflight
name before reading it — two drainers partition the set instead of racing
read-then-unlink. A crash mid-claim leaves an inflight file whose pid is
dead; the next drain recovers it (rename back if the original is absent;
if a retry rewrite already landed a newer original, hand that its waiting
time and count and drop it). Replay is idempotent, so reprocessing a
recovered entry classifies as duplicate.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .contracts import ContractViolation, validate_request
from .queue_names import name_tag
from .queue_paths import SpoolScan, scan_spool, spool_path
from .ingest import ingest_many, said_key  # ingest_many is patched in tests; keep module-level name

MAX_ATTEMPTS = 5
HISTORY_LIMIT = 5


class SpoolWriteError(RuntimeError):
    """db failed AND the spool write failed — total emit failure (exit 3)."""


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_fsynced(p: Path, mode: int | None) -> None:
    """Create one directory level durably: a newly created child is a dirty
    entry in its PARENT, so the parent gets the fsync — fsyncing only the
    leaf leaves the first-failure spool tree itself un-durable (a receipt
    that can evaporate with the directory that holds it)."""
    try:
        p.mkdir()
        created = True
    except FileExistsError:
        created = False
    if mode is not None:
        os.chmod(p, mode)
    if created:
        _fsync_dir(p.parent)


def spool_dir(root: Path) -> Path:
    state = Path(root) / "state"
    plane = state / "plane"
    spool = spool_path(root)
    _mkdir_fsynced(state, None)
    _mkdir_fsynced(plane, 0o700)
    _mkdir_fsynced(spool, 0o700)
    return spool


def quarantine_dir(root: Path) -> Path:
    q = spool_dir(root) / "quarantine"
    _mkdir_fsynced(q, 0o700)
    return q


def _write_all(fd: int, data: bytes) -> None:
    """os.write may return a SHORT count (signal, pipe pressure, quota edge);
    a single call that succeeds partially is a truncated file wearing a
    durable-success receipt. Loop over a memoryview until every byte is down."""
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
        except InterruptedError:
            continue
        if n <= 0:
            raise OSError(f"os.write returned {n} with {len(view)} bytes left")
        view = view[n:]


def _write_bytes_secure(directory: Path, name: str, data: bytes) -> Path:
    """THE one spool byte-writer (round-3/4 F6): 0600, atomic tmp+rename,
    fsync file AND directory — entries and reason sidecars alike. The tmp
    name is unique per write and opened O_EXCL|O_NOFOLLOW with an fchmod:
    a predictable shared tmp path let a pre-existing 0644 file (or symlink)
    be adopted and published at ITS mode."""
    target = directory / name
    tmp = directory / f".{name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)      # enforce regardless of umask
        _write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, target)
    _fsync_dir(directory)
    return target


RETRYABLE_SQLITE_CODES = frozenset({
    5,   # SQLITE_BUSY
    6,   # SQLITE_LOCKED
    8,   # SQLITE_READONLY  (transient perms; also the e2e test's class)
    10,  # SQLITE_IOERR
    13,  # SQLITE_FULL
    14,  # SQLITE_CANTOPEN
})


_RETRYABLE_MESSAGES = (
    # The code-less fallback (Python 3.10, synthetic exceptions): match the
    # KNOWN infrastructure classes; anything else is presumed a bug and
    # quarantines loudly (round-5 F6 — retry-everything blessed SQL bugs).
    "database is locked",
    "database table is locked",
    "database or disk is full",
    "disk i/o error",
    "unable to open database",
    "attempt to write a readonly database",
)


# The CONTENTION subset of the retryable classes: a lock another writer holds
# right now, which a short in-process pause resolves. Every other retryable
# class (readonly, I/O, full, cannot-open) is an infrastructure fault and
# spools at once — a pause would only delay the record.
TRANSIENT_LOCK_CODES = frozenset({5, 6})          # SQLITE_BUSY, SQLITE_LOCKED
_TRANSIENT_LOCK_MESSAGES = ("database is locked", "database table is locked")


def is_transient_lock(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in TRANSIENT_LOCK_CODES
    msg = str(exc).lower()
    return any(m in msg for m in _TRANSIENT_LOCK_MESSAGES)


def is_retryable(exc: sqlite3.OperationalError) -> bool:
    """Whitelist by SQLite primary error code; when no code exists (3.10 or a
    synthetic exception), fall back to message-matching the known infra
    classes — never retry-by-default."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in RETRYABLE_SQLITE_CODES
    msg = str(exc).lower()
    return any(m in msg for m in _RETRYABLE_MESSAGES)


def _write_entry_file(directory: Path, name: str, entry: dict) -> Path:
    return _write_bytes_secure(
        directory, name, (json.dumps(entry, ensure_ascii=False, default=str) + "\n").encode()
    )


def _read_entry(f: Path) -> dict | None:
    """The entry in f as spool_write lays one out, None when there is none that anybody can read."""
    try:
        entry = json.loads(f.read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    whole = isinstance(entry, dict) and all(
        isinstance(entry.get(key), kind) for key, kind in (("spooled_at", str), ("attempts", int), ("history", list)))
    return entry if whole else None


def _still_waiting(entry: dict, before: dict | None) -> dict:
    """`entry` with the waiting time and the failed drains of the same event's entry from before: sent
    again after every failed drain, an event that can never go in would otherwise wait for ever."""
    if before is None:
        return entry
    kept = {**entry, "spooled_at": min(entry["spooled_at"], before["spooled_at"])}
    if before["attempts"] > entry["attempts"]:
        kept.update(attempts=before["attempts"], history=before["history"])
    return kept


def spool_write(root: Path, finalized_requests: list[dict], error: str) -> Path:
    """Persist an already-finalized batch (event_ids + occurred_at +
    schema_version set by emit BEFORE the first db attempt — F6, §10). fsync
    file AND directory before returning: a spool 'success' that evaporates on
    power loss is a lost event wearing a receipt (round-2 F6). The name carries
    the message its transmissions name (queue_names), so a receipt check
    passes over an entry of other work (#2430), and what the batch says
    (ingest.said_key): the same event again replaces the entry that waits,
    and one that says something else waits beside it, for the drain to judge."""
    lead = finalized_requests[0]["event_id"]
    name = f"{lead}{name_tag(finalized_requests)}.{said_key(finalized_requests)}.json"
    entry = {
        "event_ids": [r["event_id"] for r in finalized_requests],
        "spooled_at": datetime.now(timezone.utc).isoformat(),
        "error": error,
        "attempts": 0,
        "history": [],
        "requests": finalized_requests,
    }
    try:
        waiting = spool_dir(root)
        return _write_entry_file(waiting, name, _still_waiting(entry, _read_entry(waiting / name)))
    except OSError as exc:
        raise SpoolWriteError(f"db failed ({error}) AND spool failed ({exc})") from exc


def oldest_spooled_at(paths: list[Path]) -> str | None:
    """Oldest `spooled_at` across pending entries — the one reader of that
    field, shared by the trust panel and the CLI surfaces."""
    oldest = None
    for f in paths:
        try:
            at = json.loads(f.read_text()).get("spooled_at")
        except (OSError, json.JSONDecodeError):
            continue
        if at and (oldest is None or at < oldest):
            oldest = at
    return oldest


def spool_entries(root: Path) -> list[dict]:
    out = []
    scan = scan_spool(root)
    if scan.spool_state == "unreadable":
        raise OSError("spool directory is unreadable")
    for f in scan.pending:
        try:
            data = json.loads(f.read_text())
        except (json.JSONDecodeError, OSError):
            data = None
        if not isinstance(data, dict):
            data = {"event_ids": None, "spooled_at": None, "attempts": None}
        data["_file"] = f.name
        out.append(data)
    return out


@dataclass(frozen=True)
class QuarantineMove:
    source: Path
    target: Path

    def matches(self, digest: str) -> bool:
        reason = self.target.with_name(self.target.name + ".reason")
        return (all(not p.is_symlink() and p.is_file() for p in (self.target, reason))
                and hashlib.sha256(self.target.read_bytes()).hexdigest() == digest)

    def sync(self) -> None:
        # A cross-directory rename dirties both directories. Persist the
        # destination before the source so a crash cannot lose the entry.
        _fsync_dir(self.target.parent)
        _fsync_dir(self.source.parent)


def move_to_quarantine(root: Path, f: Path, reason: str, as_name: str | None = None) -> QuarantineMove:
    """Move once, then call sync() on the result. Staged replay can retry
    the sync alone once the file is no longer discoverable in staging."""
    q = quarantine_dir(root)
    if f.parent != q.parent:
        # A failed first mkdir sync leaves a visible directory. Before
        # removing a source outside spool/, persist both destination names
        # even on retry, when mkdir alone would skip these syncs.
        _fsync_dir(q.parent.parent)  # plane/ owns spool/
        _fsync_dir(q.parent)         # spool/ owns quarantine/
    name = as_name or f.name
    _write_bytes_secure(q, name + ".reason", (reason + "\n").encode())
    os.chmod(f, 0o600)          # a malformed file arrived at ITS creator's mode
    os.replace(f, q / name)
    return QuarantineMove(f, q / name)


def quarantine_entry(root: Path, f: Path, reason: str, as_name: str | None = None) -> None:
    """Drain and the operator CLI finish the move synchronously. `as_name`
    restores the original basename of a claimed (inflight-renamed) file."""
    move_to_quarantine(root, f, reason, as_name).sync()


@dataclass(frozen=True)
class DrainReport:
    ingested: int = 0
    duplicates: int = 0
    quarantined: int = 0
    remaining: int = 0
    attempted: int = 0  # batches read/validated, not individual facts
    refused: tuple[str, ...] = ()
    limited: bool = False


def _spool_envelope_problem(data) -> str | None:
    """Shape-check the spool envelope BEFORE any field access: a non-object
    top level crashed the whole drain, and an empty requests list read as a
    vacuous all-duplicates and was silently deleted."""
    if not isinstance(data, dict):
        return f"top level must be an object, got {type(data).__name__}"
    reqs = data.get("requests")
    if not isinstance(reqs, list):
        return f"requests must be a list, got {type(reqs).__name__}"
    if not reqs:
        return "requests is empty — nothing this entry could replay"
    bad = next((r for r in reqs if not isinstance(r, dict)), None)
    if bad is not None:
        return f"request members must be objects, got {type(bad).__name__}"
    return None


_INFLIGHT_RE = re.compile(r"\.inflight\.(\d+)\.[0-9a-f]+$")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _claim(f: Path) -> Path | None:
    """Rename-to-claim: exactly one drainer wins; the loser sees the original
    gone and skips instead of dying on read/unlink of a vanished path."""
    claimed = f.with_name(f"{f.name}.inflight.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        os.rename(f, claimed)
    except FileNotFoundError:
        return None
    return claimed


def _recover_stale_inflight(sd: Path, reviewed: bool) -> None:
    """A drainer that died mid-claim leaves an inflight file. Only DEAD-pid
    claims are touched — a live drainer's claim is its property. If the
    original name exists again, a retry rewrite landed newer content and the
    stale claim is the older copy: drop it, its waiting time and count handed
    on, unless this drain takes entries as they were `reviewed`, by content.
    Otherwise rename back and let idempotent replay classify it."""
    for f in sd.glob("*.json.inflight.*"):
        m = _INFLIGHT_RE.search(f.name)
        if not m or _pid_alive(int(m.group(1))):
            continue
        orig = sd / f.name[: f.name.index(".inflight.")]
        try:
            if orig.exists():
                newer = _read_entry(orig)
                if newer is not None and not reviewed:
                    _write_entry_file(sd, orig.name, _still_waiting(newer, _read_entry(f)))
                f.unlink()
            else:
                os.rename(f, orig)
        except OSError:
            continue
    _fsync_dir(sd)


def _unclaim(claimed: Path, original: Path) -> None:
    """Preserve both nodes on a collision; an inflight claim remains visible."""
    try:
        os.link(claimed, original)
    except FileExistsError:
        return
    claimed.unlink()
    _fsync_dir(original.parent)


def drain(root: Path, conn: sqlite3.Connection, host_uid: str, *,
          approved: dict[str, str] | None = None, max_batches: int | None = None,
          deadline: float | None = None) -> DrainReport:
    """Replay through the existing ingest owner. Optional activation bounds admit
    only reviewed filename/content hashes and stop STARTING work at the deadline;
    an atomic ingest/fsync already in progress is never reported cancelled.
    """
    sd = spool_dir(root)
    _recover_stale_inflight(sd, reviewed=approved is not None)
    ingested = duplicates = quarantined = 0
    attempted, refused, limited = 0, [], False
    claims: list[tuple[str, Path]] = []
    candidates = sorted(sd.glob("*.json"))
    if approved is not None:
        refused.extend(sorted(set(approved) - {f.name for f in candidates}))
    for f in candidates:
        if approved is not None and f.name not in approved:
            continue
        if (max_batches is not None and len(claims) >= max_batches
                or deadline is not None and time.monotonic() >= deadline):
            limited = True
            break
        claimed = _claim(f)
        if claimed is not None:
            claims.append((f.name, claimed))
    entries = []
    for orig_name, claimed in claims:
        if deadline is not None and time.monotonic() >= deadline:
            _unclaim(claimed, sd / orig_name)
            limited = True
            continue
        attempted += 1
        try:
            content = claimed.read_bytes()
            if approved is not None and hashlib.sha256(content).hexdigest() != approved[orig_name]:
                _unclaim(claimed, sd / orig_name)
                refused.append(orig_name)
                continue
            data = json.loads(content)
        except (json.JSONDecodeError, OSError) as exc:
            quarantine_entry(root, claimed, f"malformed spool file: {exc}", as_name=orig_name)
            quarantined += 1
            continue
        problem = _spool_envelope_problem(data)
        if problem is not None:
            quarantine_entry(root, claimed, f"malformed spool entry: {problem}", as_name=orig_name)
            quarantined += 1
            continue
        entries.append((data.get("spooled_at") or "", orig_name, claimed, data))
    for _, orig_name, claimed, entry in sorted(entries, key=lambda e: (e[0], e[1])):
        if deadline is not None and time.monotonic() >= deadline:
            _unclaim(claimed, sd / orig_name)
            limited = True
            continue
        try:
            items = [validate_request(r) for r in entry["requests"]]
        except ContractViolation as exc:
            quarantine_entry(root, claimed, f"contract violation on drain: {exc}", as_name=orig_name)
            quarantined += 1
            continue
        try:
            results = ingest_many(conn, items, host_uid=host_uid)
        except sqlite3.OperationalError as exc:
            if not is_retryable(exc):
                # Missing table / SQL typo are OperationalError too — bugs,
                # not infrastructure (round-4 F6).
                quarantine_entry(root, claimed, f"non-retryable operational: {exc}", as_name=orig_name)
                quarantined += 1
                continue
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["error"] = str(exc)
            history = entry.get("history")
            if not isinstance(history, list):
                history = []
            history.append({"at": datetime.now(timezone.utc).isoformat(), "error": str(exc)})
            entry["history"] = history[-HISTORY_LIMIT:]
            if entry["attempts"] >= MAX_ATTEMPTS:
                _write_entry_file(sd, claimed.name, entry)
                quarantine_entry(root, sd / claimed.name, f"retries exhausted: {exc}", as_name=orig_name)
                quarantined += 1
            else:
                _write_entry_file(sd, orig_name, entry)
                claimed.unlink()
            continue
        except Exception as exc:  # noqa: BLE001 — integrity/programming: poison
            quarantine_entry(root, claimed, f"non-retryable on drain: {exc}", as_name=orig_name)
            quarantined += 1
            continue
        if all(r.duplicate for r in results):
            duplicates += 1
        else:
            ingested += 1
        claimed.unlink()  # only after committed ingestion
    remaining = len(list(sd.glob("*.json")))
    return DrainReport(ingested, duplicates, quarantined, remaining,
                       attempted, tuple(refused), limited)
