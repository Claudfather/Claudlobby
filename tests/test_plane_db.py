from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from claudlobby.plane.db import connect, connect_ro, db_file, db_path
from claudlobby.plane.migrations import SCHEMA_USER_VERSION, migrate
from tests.plane_setup import initialize_plane


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(db_path(tmp_path))
    migrate(c)
    yield c
    c.close()


def test_db_path_shape(tmp_path: Path):
    p = db_path(tmp_path)
    assert p == tmp_path / "state" / "plane" / "plane.db"
    assert p.parent.is_dir()


@pytest.mark.parametrize("name", ["floor%20one", "floor?one", "floor#one"])
def test_connect_ro_reads_the_literal_path(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    for root in ("floor one", name):
        with closing(connect(db_path(tmp_path / root))) as db:
            db.execute("CREATE TABLE marker (name TEXT)")
            db.execute("INSERT INTO marker VALUES (?)", (root,))

    with closing(connect_ro(db_file(Path(name)))) as db:
        assert db.execute("SELECT name FROM marker").fetchone()[0] == name
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1
        db.execute("PRAGMA query_only = 0")  # The file itself must still be read-only.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM marker")


def test_pragmas(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_file_modes_hardened(tmp_path):
    import os as _os, stat as _stat
    p = db_path(tmp_path)
    connect(p).close()
    assert _stat.S_IMODE(_os.stat(p).st_mode) == 0o600
    assert _stat.S_IMODE(_os.stat(p.parent).st_mode) == 0o700


def test_migration_failure_is_atomic(tmp_path, monkeypatch):
    """Round-2 F2: a failing script must leave NO tables and version 0 —
    the script owns BEGIN IMMEDIATE...COMMIT, so partial DDL cannot commit."""
    import claudlobby.plane.migrations as mig
    monkeypatch.setattr(mig, "_migration_files",
        lambda: [(1, "BEGIN IMMEDIATE; CREATE TABLE t1 (x); THIS IS NOT SQL; COMMIT;")])
    c = connect(db_path(tmp_path))
    import pytest as _pytest, sqlite3 as _sq
    with _pytest.raises(_sq.OperationalError):
        mig.migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert names == []
    c.close()


def test_migrate_sets_user_version_and_is_idempotent(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_USER_VERSION
    assert migrate(conn) == SCHEMA_USER_VERSION  # second run: no-op


def test_permission_index_upgrade_keeps_untrusted_details_and_exact_candidates(tmp_path):
    initialize_plane(tmp_path, schema_version=13)
    c = connect(db_path(tmp_path))
    c.executemany(
        "INSERT INTO ingest_ledger (ingest_seq,event_id,family,ingested_at) "
        "VALUES (?,?,'system_event','t')",
        [(n, f"ev_{n:032x}") for n in range(1, 5)])
    c.executemany(
        "INSERT INTO events (ingest_seq,event_id,schema_version,occurred_at,"
        "ingested_at,host_uid,fleet_uid,emitter,kind,event,detail,detail_truncated) "
        "VALUES (?,?,1,'t','t','host','fleet','emitter','system',?,?,?)",
        [(n, f"ev_{n:032x}", event, detail, truncated)
         for n, event, detail, truncated in [
             (1, "permission_requested", '{"task_id":"task"}', 0),
             (2, "permission_requested", "malformed JSON", 0),
             (3, "permission_requested", '{"task_id":"task"}', 1),
             (4, "heartbeat", '{"task_id":"task"}', 0)]])
    c.commit()
    before = c.execute("SELECT * FROM events ORDER BY ingest_seq").fetchall()
    assert migrate(c) == SCHEMA_USER_VERSION
    assert c.execute("SELECT * FROM events ORDER BY ingest_seq").fetchall() == before
    query = ("SELECT ingest_seq FROM events INDEXED BY idx_events_permission_requests "
             "WHERE kind='system' AND event='permission_requested' AND detail_truncated=0 "
             "AND fleet_uid=? AND emitter=? AND CASE WHEN json_valid(detail) "
             "THEN json_extract(detail, '$.task_id') END IN (?)")
    assert [row[0] for row in c.execute(query, ("fleet", "emitter", "task"))] == [1]
    assert any("idx_events_permission_requests" in row[3] for row in
               c.execute("EXPLAIN QUERY PLAN " + query, ("fleet", "emitter", "task")))
    assert migrate(c) == SCHEMA_USER_VERSION
    c.close()


def test_newest_ack_seeks_readable_cursor_without_scanning_system_history(conn):
    from claudlobby.plane.queries import NEWEST_ACK_SQL

    rows = [
        (1, "reports_acked", "viewer", "newer-clock", '{"acked_through_seq":7}'),
        (2, "reports_acked", "viewer", "older-clock", '{"acked_through_seq":11}'),
        (3, "reports_acked", "viewer", "t", '{"acked_through_seq":"99"}'),
        (4, "reports_acked", "other", "t", '{"acked_through_seq":900}'),
    ] + [(n, "heartbeat", "viewer", "t", "{}") for n in range(5, 12_005)]
    conn.executemany(
        "INSERT INTO ingest_ledger (ingest_seq,event_id,family,ingested_at) "
        "VALUES (?,?,'system_event','t')",
        [(n, f"ev_{n:032x}") for n, *_ in rows])
    conn.executemany(
        "INSERT INTO events (ingest_seq,event_id,schema_version,occurred_at,"
        "ingested_at,host_uid,fleet_uid,emitter,kind,event,subject_kind,subject_uid,subject_alias,detail) "
        "VALUES (?,?,1,?,'t','host','fleet','emitter','system',?,'actor',?,'alias',?)",
        [(n, f"ev_{n:032x}", timestamp, event, subject, detail)
         for n, event, subject, timestamp, detail in rows])
    conn.commit()
    sql = NEWEST_ACK_SQL.format(ph="?")
    assert any("idx_events_reports_acked" in row[3] for row in
               conn.execute("EXPLAIN QUERY PLAN " + sql, ("viewer", "viewer")))
    steps = 0
    def bounded_work():
        nonlocal steps
        steps += 1
        return int(steps > 100)
    conn.set_progress_handler(bounded_work, 1000)
    try:
        assert tuple(conn.execute(sql, ("viewer", "viewer")).fetchone()) == (
            11, None, None, "older-clock", "alias", 2)
        assert conn.execute(sql, ("absent", "absent")).fetchone() is None
    finally:
        conn.set_progress_handler(None, 0)


def test_expected_tables(conn):
    names = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {
        "ingest_ledger", "identity_registry", "communications",
        "work_items", "assignments", "workstreams", "events",
    } <= names


def test_downgrade_refused(tmp_path: Path):
    c = connect(db_path(tmp_path))
    c.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION + 100}")
    with pytest.raises(RuntimeError, match="newer than this code"):
        migrate(c)


def test_ingest_ledger_seq_monotonic(conn):
    for i in range(3):
        conn.execute(
            "INSERT INTO ingest_ledger (event_id, family, ingested_at)"
            " VALUES (?, 'task_event', '2026-01-01T00:00:00+00:00')",
            (f"ev_{i:032x}",),
        )
    seqs = [r[0] for r in conn.execute("SELECT ingest_seq FROM ingest_ledger ORDER BY ingest_seq")]
    assert seqs == sorted(seqs) and len(seqs) == 3


def test_kind_matrix_executed_against_installed_schema():
    """Round-3 F3: EXHAUSTIVE — every vocabulary member accepted; every
    required-field omission rejected; every DERIVED-forbidden column rejected.
    Round 2's hand-listed probes missed subject_kind NULL on declaration and
    off-kind actor/session — derivation closes the class."""
    import sqlite3 as sq

    import pytest as _pytest

    from claudlobby.plane import contracts as c
    from claudlobby.plane.db import connect
    from claudlobby.plane.migrations import migrate

    conn = connect(":memory:")
    migrate(conn)

    VALID = {
        "transmission": {"msg_id": "msg_" + "0" * 32, "carrier": "tmux",
                          "attempt_no": 1},
        "task": {"work_item_id": "wi_" + "0" * 32},
        "workstream": {"workstream_id": "ws-x"},
        "system": {},
        "declaration": {"subject_kind": "vault",
                         "subject_uid": "vault_" + "0" * 32},
    }
    FIRST_TOKEN = {"transmission": "send_attempted", "task": "progress",
                   "workstream": "progressed", "system": "restart",
                   "declaration": "revision_seen"}
    FVALS = {"event": "progress", "carrier": "tmux", "attempt_no": 2,
             "carrier_ref": "x", "msg_id": "msg_" + "1" * 32,
             "work_item_id": "wi_" + "1" * 32,
             "assignment_id": "asg_" + "1" * 32, "workstream_id": "ws-y",
             "subject_kind": "actor", "subject_uid": "actor_" + "1" * 32,
             "subject_alias": "bot:f/x", "actor_uid": "actor_" + "2" * 32,
             "session_uid": "sess_" + "1" * 32, "severity": "notice",
             "deadline": "t", "successor_id": "x", "renewed_until": "t"}
    eid = [100]

    def attempt(row: dict):
        # Round-4 F3: the ledger's AUTOINCREMENT assigns ingest_seq — use the
        # cursor's lastrowid (a synthetic counter breaks the FK, which the
        # real connection enforces: foreign_keys=ON). Savepoint per attempt so
        # expected failures leave no ledger residue.
        eid[0] += 1
        conn.execute("SAVEPOINT probe")
        try:
            cur = conn.execute(
                "INSERT INTO ingest_ledger (event_id, family, ingested_at)"
                " VALUES (?, 'probe', 't')", (f"ev_{eid[0]:032x}",))
            seq = cur.lastrowid
            cols = {"ingest_seq": seq, "event_id": f"ev_{eid[0]:032x}",
                    "schema_version": "1", "occurred_at": "t",
                    "ingested_at": "t", "host_uid": "h", "emitter": "e", **row}
            names = tuple(cols)
            conn.execute(
                f"INSERT INTO events ({','.join(names)})"
                f" VALUES ({','.join('?' * len(names))})",
                tuple(cols.values()))
        except BaseException:
            conn.execute("ROLLBACK TO probe")
            conn.execute("RELEASE probe")
            raise
        conn.execute("RELEASE probe")

    for kind, manifest in c.KIND_MANIFEST.items():
        base = {"kind": kind, "event": FIRST_TOKEN[kind], **VALID[kind]}
        # 1) EVERY vocabulary member is accepted — under a carrier the
        #    carrier/state matrix permits (#1372 F12: pane facts are tmux-only,
        #    carrier_accepted telegram-only; derived from the contracts SSOT,
        #    never a hand list). Each carrier-restricted token is ALSO probed
        #    with a wrong carrier and must be refused.
        for token in (manifest["vocab"] or (FIRST_TOKEN[kind],
                                            "brand-new-machinery-type")):
            row = {**base, "event": token}
            allowed = c._CARRIER_ONLY_STATES.get(token) if kind == "transmission" else None
            if allowed is not None:
                # EVERY allowed carrier accepted, EVERY disallowed rejected —
                # allowed[0]-only left a can't-drift claim false (#1372
                # re-verify: dropping telegram-bridge from carrier_accepted
                # stayed green under the old single-carrier probe).
                for ok_carrier in allowed:
                    attempt({**row, "carrier": ok_carrier})
                for bad_carrier in c.CARRIERS:
                    if bad_carrier not in allowed:
                        with _pytest.raises(sq.IntegrityError):
                            attempt({**row, "carrier": bad_carrier})
            else:
                attempt(row)
        if manifest["vocab"] is not None:
            with _pytest.raises(sq.IntegrityError):
                attempt({**base, "event": "no-such-token"})
        # 2) EVERY required-field omission is rejected (incl. event=None):
        for req in manifest["require"]:
            with _pytest.raises(sq.IntegrityError):
                attempt({**base, req: None})
        # 3) EVERY derived-forbidden column is rejected:
        for col in c.kind_forbidden(kind):
            with _pytest.raises(sq.IntegrityError):
                attempt({**base, col: FVALS[col]})
        # 4) EVERY allowed (optional) column is individually ACCEPTED
        #    (round-4 note: parity claimed exhaustive without proving this half):
        for col in manifest["allowed"]:
            attempt({**base, col: FVALS[col]})
        # 5) allowed GROUPS — EVERY nonempty subset enumerated (round-6):
        #    valid iff the subset contains the full anchor; dependents are
        #    legal only alongside it. For system's 2-anchor+1-dependent
        #    group: 7 subsets → 2 accepted ({kind,uid}, {kind,uid,alias}),
        #    5 rejected. Totals (PR-B recount): 52 accepted / 85 rejected / 0 —
        #    carrier_queued + supplied_id_not_open joined the vocabularies and
        #    the three carrier-restricted tokens each gained a wrong-carrier
        #    rejection probe (#1372 F12).
        from itertools import chain, combinations

        GROUP_VALS = {"subject_kind": "actor",
                      "subject_uid": "actor_" + "3" * 32,
                      "subject_alias": "bot:f/g"}
        for group in manifest.get("allowed_groups", ()):
            members = tuple(group["anchor"]) + tuple(group["dependent"])
            anchor = set(group["anchor"])
            for subset in chain.from_iterable(
                combinations(members, n) for n in range(1, len(members) + 1)
            ):
                row = {**base, **{g: GROUP_VALS[g] for g in subset}}
                if anchor <= set(subset):
                    attempt(row)
                else:
                    with _pytest.raises(sq.IntegrityError):
                        attempt(row)

    with _pytest.raises(sq.IntegrityError):     # dead vocabulary stays dead
        attempt({"kind": "task", "work_item_id": "wi_" + "2" * 32,
                 "event": "receiver_acknowledged"})
    conn.close()


def test_envelope_is_17_columns_on_every_lane_b_table():
    from claudlobby.plane.db import connect
    from claudlobby.plane.migrations import migrate

    conn = connect(":memory:")
    migrate(conn)
    ENVELOPE = ["ingest_seq", "event_id", "schema_version", "occurred_at",
                "observed_at", "ingested_at", "host_uid", "fleet_uid",
                "emitter", "source_ref", "correlation_id", "causation_id",
                "trace_id", "span_id", "origin", "import_batch", "confidence"]
    for table in ("communications", "work_items", "assignments",
                  "workstreams", "events"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert cols[:17] == ENVELOPE, f"{table} envelope drift: {cols[:17]}"
    conn.close()


def test_duplicate_event_id_rejected_by_ledger(conn):
    conn.execute(
        "INSERT INTO ingest_ledger (event_id, family, ingested_at)"
        " VALUES ('ev_' || printf('%032x', 7), 'task_event', 't')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ingest_ledger (event_id, family, ingested_at)"
            " VALUES ('ev_' || printf('%032x', 7), 'task_event', 't')"
        )


def test_registry_bootstrap_never_mistakes_retained_history_for_new_storage(conn):
    from claudlobby.plane.registry_emit import _has_ingest_history

    assert not _has_ingest_history(conn)
    # Retention can leave every family empty but NEVER deletes its ledger.
    conn.execute(
        "INSERT INTO ingest_ledger (event_id, family, ingested_at)"
        " VALUES ('ev_' || printf('%032x', 1), 'metric_sample', 't')"
    )
    assert _has_ingest_history(conn)
    # Even outside the supported retention contract, a cleared ledger must
    # not authorize a new identity over its persistent sequence watermark.
    conn.execute("DELETE FROM ingest_ledger")
    assert _has_ingest_history(conn)


def test_concurrent_first_emitters_on_a_fresh_plane_all_land_none_spooled(tmp_path):
    """Two or three cold CLIs racing the very first write of a plane used to
    lose one batch to the spool ("database is locked" — the fresh-file case
    SQLite refuses to wait on, busy_timeout or not; measured 3 of 10 pairs).
    Phase B makes the pair routine: a door's detached fleet event lands
    beside the door's own emission. A retryable lock is retried in-process;
    the spool stays the last resort. SQL is initialized explicitly before
    the first concurrent writers; ordinary emitters never migrate it."""
    import json
    import subprocess
    import sys
    cli = Path(sys.executable).parent / "claudlobby"
    losses = 0
    for trial in range(4):
        root = tmp_path / f"t{trial}" / "root"
        (root / "state" / "plane").mkdir(parents=True)
        initialize_plane(root)
        (root / "local" / "f").mkdir(parents=True)
        (root / "local" / "f" / "fleet.yaml").write_text("fleet:\n  manager: w1\n  name: f\n  bots:\n    w1:\n")
        files = []
        for i in range(3):
            batch = {"events": [{"event_type": "system", "emitter": "t", "fleet": "f",
                                 "payload": {"event": "daemon_started", "data": {"i": i}}}]}
            f = root / f"batch{i}.json"
            f.write_text(json.dumps(batch))
            files.append(f)
        procs = [subprocess.Popen([str(cli), "--root", str(root), "plane", "emit-batch", "--file", str(f)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for f in files]
        errs = [p.communicate()[1] for p in procs]
        assert all(p.returncode == 0 for p in procs), errs
        n = connect(root / "state" / "plane" / "plane.db").execute("SELECT COUNT(*) FROM events").fetchone()[0]
        spooled = list((root / "state" / "plane" / "spool").glob("*")) if (root / "state" / "plane" / "spool").exists() else []
        if n != 3 or spooled:
            losses += 1
    assert losses == 0
