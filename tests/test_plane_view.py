"""Phase-4 view daemon battery (design walk 2026-08-28).

Pins the walk's rulings as behavior: strictly read-only structurally; the
panel-state envelope on every endpoint (absent/unreadable are typed states
with remediation — never a zero); story-first thread assembly (dispatch +
delivery + reports + closure as ONE thread, alias-first names, telegram
destinations resolved through channels.json); SSE cursor semantics.
"""

from __future__ import annotations

from tests.plane_setup import initialize_plane

import json
import os
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from claudlobby.plane.emit_api import emit_batch  # noqa: E402
from tests.package_fixtures import source_package  # noqa: E402
from claudlobby.paths import load_lib_module  # noqa: E402
from claudlobby.plane.view import create_app  # noqa: E402

H = "a" * 32


def _full_capture(root: Path) -> None:
    d = root / "state" / "plane"
    d.mkdir(parents=True, exist_ok=True)
    (d / "capture.json").write_text('{"*": "full"}')


def _seed_conversation(root: Path) -> None:
    """A full story: erlich dispatches ramanujan (work item + assignment +
    dispatch comm), delivery queued then delivered, ramanujan accepts,
    reports progress, completes — plus one telegram notice."""
    _full_capture(root)
    mgr, worker = "bot:f/erlich", "bot:f/ramanujan"
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "t", "fleet": "f",
         "payload": {"work_item_id": f"wi_{H}", "title": "Review PR #7768",
                     "created_by": mgr, "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": "t", "fleet": "f",
         "payload": {"assignment_id": f"asg_{H}", "work_item_id": f"wi_{H}",
                     "assignee": worker, "assigned_by": mgr,
                     "dispatch_msg_id": f"msg_{H}"}},
        {"event_type": "communication", "emitter": "t", "fleet": "f",
         "payload": {"msg_id": f"msg_{H}", "sender": mgr,
                     "recipient": worker, "message_class": "task_request",
                     "command_type": "task", "work_item_id": f"wi_{H}",
                     "assignment_id": f"asg_{H}",
                     "body": "Please review PR #7768 and post a verdict."}},
    ])
    for state in ("carrier_queued", "pane_submitted"):
        emit_batch(root, [{
            "event_type": "transmission", "emitter": "t", "fleet": "f",
            "payload": {"msg_id": f"msg_{H}", "attempt_no": 1,
                        "carrier": "tmux", "destination": "ramanujan",
                        "state": state}}])
    reply = "msg_" + "b" * 32
    emit_batch(root, [
        {"event_type": "communication", "emitter": "t", "fleet": "f",
         "payload": {"msg_id": reply, "sender": worker, "recipient": mgr,
                     "message_class": "report", "work_item_id": f"wi_{H}",
                     "reply_to_msg_id": f"msg_{H}",
                     "body": "Verdict posted: approve with two nits."}},
        {"event_type": "task", "emitter": "t", "fleet": "f",
         "payload": {"event": "completed", "work_item_id": f"wi_{H}",
                     "assignment_id": f"asg_{H}", "actor": worker}},
    ])
    emit_batch(root, [{
        "event_type": "communication", "emitter": "t", "fleet": "f",
        "payload": {"msg_id": "msg_" + "c" * 32, "sender": worker,
                    "recipient_raw": "-100999", "message_class": "notice",
                    "body": "FYI: verdict posted."}}])


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path, package=source_package()))


# ---------------------------------------------------------------------------
# Ruling: strictly read-only, structurally
# ---------------------------------------------------------------------------

def test_no_write_routes_exist(tmp_path):
    app = create_app(tmp_path, package=source_package())
    for route in app.routes:
        methods = getattr(route, "methods", None)
        if methods:
            assert methods <= {"GET", "HEAD"}, (route.path, methods)


def test_channel_shows_bounded_checkin_history_without_a_telegram_conversation(tmp_path):
    from tests.test_checkins_cli import _decision, _query, F

    for i in range(12):
        _decision(tmp_path, "lead", f"ck_{i:032x}", age_h=i,
                  action="ask", raise_={"decided": True, "reason": "Which goal next?", "held": []})
    client = TestClient(create_app(tmp_path, package=source_package()))
    data = client.get("/api/channel", params={"fleet": F}).json()["data"]
    assert data["threads"] == []
    assert data["checkins_state"] == "ok" and data["checkins_truncated"]
    assert len(data["checkins"]) == data["checkins_limit"] == 10
    canonical = _query(tmp_path, limit=10)
    assert [r["checkin_id"] for r in data["checkins"]] == [r["checkin_id"] for r in canonical]
    assert data["checkins"][0]["actor_uid"] == canonical[0]["actor_uid"]
    assert data["checkins"][0]["actor_alias"] == f"bot:{F}/lead"
    assert data["checkins"][0]["reason"] == "Which goal next?"
    assert client.get("/api/channel").json()["data"]["checkins"] == data["checkins"]
    assert client.get("/api/channel?fleet=other").json()["state"] == "unknown"


def test_checkin_read_failure_does_not_hide_conversations_or_claim_no_decisions(tmp_path, monkeypatch):
    from claudlobby.commands import checkins
    from tests.test_checkins_cli import _decision, CK1

    _seed_conversation(tmp_path)
    _decision(tmp_path, "lead", CK1, age_h=0)
    original = checkins.collect_checkins
    def unavailable(*args, **kwargs):
        assert kwargs["include_dispatches"] is False
        if args[1] == "f":
            raise ValueError("unreadable recorded detail")
        return original(*args, **kwargs)
    monkeypatch.setattr(checkins, "collect_checkins", unavailable)
    data = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()["data"]
    assert data["threads"] and data["checkins_state"] == "unavailable"
    assert [r["checkin_id"] for r in data["checkins"]] == [CK1]


def test_channel_reads_only_the_selected_installation(tmp_path):
    empty, active = tmp_path / "team one", tmp_path / "team%20one"
    initialize_plane(empty)
    _seed_conversation(active)
    for root in (empty, active):
        client = TestClient(create_app(root, package=source_package()))
        result = client.get("/api/channel").json()
        assert bool(result["data"]["threads"]) == (root == active)


def test_connections_are_query_only(tmp_path):
    import sqlite3

    from claudlobby.plane import view

    _seed_conversation(tmp_path)
    conn = view._ro_conn(tmp_path / "state" / "plane" / "plane.db")
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO ingest_ledger (event_id, family,"
                     " ingested_at) VALUES ('x', 'y', 'z')")
    conn.close()


# ---------------------------------------------------------------------------
# Ruling: panel-state envelope — absent/unreadable are typed, never zero
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/api/summary", "/api/channel",
                                  "/api/tasks", "/api/waiting", "/api/identities",
                                  "/api/fleets", "/api/overview", "/api/keys", "/api/jobs"])
def test_absent_db_is_a_typed_state(client, path):
    body = client.get(path).json()
    assert body["state"] == "absent"
    assert "remediation" in body
    assert "data" not in body  # never a fabricated zero


def test_dir_at_db_path_is_absent_not_unreadable(tmp_path):
    """source_state's decided-once rule: a directory where a file belongs is
    ABSENT — an unreadable+check-permissions answer sends someone to chmod a
    path that is simply not a file (the first version got this backwards;
    gauntlet)."""
    (tmp_path / "state" / "plane").mkdir(parents=True)
    (tmp_path / "state" / "plane" / "plane.db").mkdir()  # a dir, not a db
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/summary").json()
    assert body["state"] == "absent"


def test_unreadable_db_is_distinct_from_absent(tmp_path):
    d = tmp_path / "state" / "plane"
    d.mkdir(parents=True)
    db = d / "plane.db"
    db.write_bytes(b"x")
    db.chmod(0)  # exists, cannot be opened
    try:
        body = TestClient(create_app(tmp_path, package=source_package())).get("/api/summary").json()
    finally:
        db.chmod(0o600)
    assert body["state"] == "unreadable"


def test_healthz_503_when_absent(client):
    r = client.get("/healthz")
    assert r.status_code == 503
    assert r.json()["state"] == "absent"


@pytest.mark.parametrize("admitted", [False, True])
def test_envelope_interrupts_sql_after_admission_and_releases_connection(tmp_path, monkeypatch, admitted):
    import sqlite3
    from types import SimpleNamespace
    from claudlobby.plane import view

    initialize_plane(tmp_path)
    ticks = []
    def clock():
        ticks.append(len(ticks) * 2.0)
        return ticks[-1]
    monkeypatch.setattr(view, "time", SimpleNamespace(monotonic=clock))
    opened = []
    original = view._ro_conn
    def connect(db):
        conn = original(db)
        opened.append(conn)
        return conn
    monkeypatch.setattr(view, "_ro_conn", connect)
    def admission(conn):
        assert conn.in_transaction
        # The real source admission replaces then clears its own handler.
        conn.set_progress_handler(lambda: 0, 10_000)
        conn.execute("SELECT 1").fetchone()
        conn.set_progress_handler(None, 0)
    def expensive(conn):
        return conn.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL"
                            " SELECT x+1 FROM n WHERE x<1000000000)"
                            " SELECT sum(x) FROM n").fetchone()[0]
    result = view._envelope(tmp_path, expensive,
                            admit_connection=admission if admitted else None,
                            snapshot=True)
    assert result["state"] == "unreadable" and "data" not in result
    assert result["reason"] == "query_timeout"
    assert result["remediation"] == "query timed out — retry this read"
    assert ticks[-1] == view._QUERY_SECONDS  # real VM callback reached cutoff
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
    # No expired state or interrupted connection leaks into a following read.
    ticks.clear()
    healthy = view._envelope(tmp_path, lambda conn: conn.execute("SELECT 7").fetchone()[0])
    assert healthy["state"] == "ok" and healthy["data"] == 7
    assert "last_ingest_seq" in healthy["provenance"]


@pytest.mark.parametrize("outcome", ["ok", "unknown", "detail", "short"])
def test_envelope_budget_includes_success_and_error_provenance(tmp_path, monkeypatch, outcome):
    from types import SimpleNamespace
    from claudlobby.plane import view

    initialize_plane(tmp_path)
    elapsed = 0.0
    monkeypatch.setattr(view, "time", SimpleNamespace(monotonic=lambda: elapsed))
    def body(conn):
        nonlocal elapsed
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        elapsed = 9.0
        if outcome == "unknown":
            raise view.UnknownFleet("not this fleet")
        if outcome == "detail":
            raise view.TaskDetailError("unknown", "not this task")
        return {"private": "must not escape on timeout"}
    def provenance(root, conn):
        nonlocal elapsed
        # Body used most of the SAME budget; provenance must not get ten more
        # seconds, including when called from a typed exception handler.
        elapsed = 10.0
        if outcome == "short":
            # A short statement may not reach the VM callback interval.
            return {"head": conn.execute("SELECT 1").fetchone()[0]}
        return conn.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL"
                            " SELECT x+1 FROM n WHERE x<1000000000)"
                            " SELECT sum(x) FROM n").fetchone()[0]
    monkeypatch.setattr(view, "_provenance", provenance)
    result = view._envelope(tmp_path, body)
    assert result["state"] == "unreadable" and "data" not in result
    assert result["reason"] == "query_timeout"
    assert result["remediation"] == "query timed out — retry this read"
    assert set(result["provenance"]) == {"db", "checked_at"}



@pytest.mark.parametrize("phase,statement", [
    ("reports_since", "_REPORTS_SINCE_SQL"),
    ("task_summary", None),
])
def test_overview_timeout_diagnostic_retains_real_interrupted_phase(tmp_path, monkeypatch, phase, statement):
    from types import SimpleNamespace
    from claudlobby.plane import view

    initialize_plane(tmp_path)
    ticks = []
    def clock():
        ticks.append(len(ticks) * 0.25)
        return ticks[-1]
    monkeypatch.setattr(view, "time", SimpleNamespace(monotonic=clock))
    diagnostic = view._OverviewQueryDiagnostic()
    def expensive(conn):
        return diagnostic.run(phase, lambda: conn.execute(
            "WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL"
            " SELECT x+1 FROM n WHERE x<1000000000) SELECT sum(x) FROM n").fetchone())
    result = view._envelope(tmp_path, expensive, diagnostic=diagnostic)
    assert result["reason"] == "query_timeout" and "data" not in result
    detail = result["query_diagnostic"]
    assert set(detail) == {"version", "phase", "statement", "elapsed_ms",
                           "phase_elapsed_ms", "progress_callbacks"}
    assert detail["version"] == 1
    assert (detail["phase"], detail["statement"]) == (phase, statement)
    assert 10_000 <= detail["elapsed_ms"] <= 86_400_000
    assert 0 <= detail["phase_elapsed_ms"] <= detail["elapsed_ms"]
    assert 0 < detail["progress_callbacks"] <= 1_000_000
    assert all(type(detail[k]) is int for k in
               ("elapsed_ms", "phase_elapsed_ms", "progress_callbacks"))
    # A fresh request neither inherits the failed phase nor exposes timings.
    ticks.clear()
    healthy = view._envelope(tmp_path, lambda c: c.execute("SELECT 7").fetchone()[0],
                             diagnostic=view._OverviewQueryDiagnostic())
    assert healthy["state"] == "ok" and healthy["data"] == 7
    assert "query_diagnostic" not in healthy


@pytest.mark.parametrize("outcome", ["ok", "unknown", "detail", "short"])
def test_overview_diagnostic_provenance_keeps_the_shared_deadline(tmp_path, monkeypatch, outcome):
    from types import SimpleNamespace
    from claudlobby.plane import view

    initialize_plane(tmp_path)
    elapsed = 0.0
    monkeypatch.setattr(view, "time", SimpleNamespace(monotonic=lambda: elapsed))
    def body(conn):
        nonlocal elapsed
        elapsed = 9.0
        if outcome == "unknown":
            raise view.UnknownFleet("private fleet must not escape")
        if outcome == "detail":
            raise view.TaskDetailError("unknown", "private task must not escape")
        return {"private": "must not escape"}
    def provenance(root, conn):
        nonlocal elapsed
        elapsed = 10.0
        if outcome == "short":
            return {"head": conn.execute("SELECT 1").fetchone()[0]}
        return conn.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL"
                            " SELECT x+1 FROM n WHERE x<1000000000)"
                            " SELECT sum(x) FROM n").fetchone()[0]
    monkeypatch.setattr(view, "_provenance", provenance)
    result = view._envelope(tmp_path, body, diagnostic=view._OverviewQueryDiagnostic())
    assert result["reason"] == "query_timeout" and "data" not in result
    detail = result["query_diagnostic"]
    assert (detail["phase"], detail["statement"]) == ("provenance", None)
    assert (detail["elapsed_ms"], detail["phase_elapsed_ms"]) == (10_000, 1_000)
    # Explicit deadline checks are not SQLite VM callback invocations.
    assert (detail["progress_callbacks"] == 0) == (outcome == "short")


@pytest.mark.parametrize("bad", [None, [], {"phase": "private"},
    {"version": 1, "phase": "reports_since", "statement": "private SQL", "elapsed_ms": 1,
     "phase_elapsed_ms": 1, "progress_callbacks": 0},
    {"version": 1, "phase": "reports_since", "statement": "_REPORTS_SINCE_SQL", "elapsed_ms": True,
     "phase_elapsed_ms": 1, "progress_callbacks": 0},
    {"version": 1, "phase": "reports_since", "statement": "_REPORTS_SINCE_SQL", "elapsed_ms": float("nan"),
     "phase_elapsed_ms": 1, "progress_callbacks": 0},
    {"version": 1, "phase": "reports_since", "statement": "_REPORTS_SINCE_SQL", "elapsed_ms": 1,
     "phase_elapsed_ms": 2, "progress_callbacks": 0},
    {"version": 1, "phase": "reports_since", "statement": "_REPORTS_SINCE_SQL", "elapsed_ms": 1,
     "phase_elapsed_ms": 1, "progress_callbacks": 1_000_001},
], ids=["missing", "array", "unknown", "sql", "boolean", "nan", "phase-time", "work-bound"])
def test_overview_timeout_diagnostic_rejects_noncanonical_fields(bad):
    from claudlobby.plane import view

    assert view._safe_query_diagnostic(bad) is None
    class DoNotStringify:
        def __str__(self):
            pytest.fail("diagnostic stringified arbitrary data")
    assert view._safe_query_diagnostic({"version": 1, "phase": DoNotStringify(),
        "statement": None, "elapsed_ms": 1, "phase_elapsed_ms": 1,
        "progress_callbacks": 0}) is None


def test_ok_with_empty_data_is_ok(tmp_path):
    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    emit_batch(tmp_path, [{"event_type": "system", "emitter": "t",
                           "payload": {"event": "daemon_started"}}])
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    assert body["state"] == "ok"
    assert body["data"]["threads"] == []  # legitimately idle — UI's word


# ---------------------------------------------------------------------------
# Ruling: story-first threads
# ---------------------------------------------------------------------------

def test_channel_threads_the_whole_conversation(tmp_path):
    _seed_conversation(tmp_path)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    assert body["state"] == "ok"
    threads = body["data"]["threads"]
    wi = [t for t in threads if t["work_item_id"] == f"wi_{H}"]
    assert len(wi) == 1, "dispatch + report group into ONE thread"
    t = wi[0]
    assert t["title"] == "Review PR #7768"
    assert [m["message_class"] for m in t["messages"]] == [
        "task_request", "report"]
    assert [e["event"] for e in t["task_events"]] == ["completed"]
    dispatch = t["messages"][0]
    assert dispatch["sender_short"] == "erlich"       # alias-first
    assert dispatch["recipient_short"] == "ramanujan"
    assert dispatch["body"].startswith("Please review")  # full capture words
    assert [x["event"] for x in dispatch["tx"]] == [
        "carrier_queued", "pane_submitted"]           # delivery history rides
    # Server-stamped semantics (gauntlet): the client renders facts, never
    # re-derives vocabulary.
    assert [x["activated"] for x in dispatch["tx"]] == [False, True]
    assert t["delivered"] is True
    assert t["terminal"] == "completed"
    assert "recipient_raw" not in dispatch            # §11: raw id stays home



def test_channel_grouped_histories_use_key_indexes_and_keep_chronology(tmp_path, monkeypatch):
    from claudlobby.plane import view

    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    # Key order differs from ledger order, including the latest thread.
    keys = ("b" * 32, "a" * 32, "c" * 32)
    rows = []
    for key in keys:
        rows.extend([
            {"event_type": "work_item", "emitter": "t", "fleet": "f",
             "payload": {"work_item_id": f"wi_{key}", "title": "Recorded task",
                         "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
            {"event_type": "communication", "emitter": "t", "fleet": "f",
             "payload": {"msg_id": f"msg_{key}", "sender": "bot:f/mgr",
                         "recipient": "bot:f/worker", "message_class": "chat",
                         "work_item_id": f"wi_{key}", "body": "Recorded message"}},
        ])
    for state, event in (("carrier_queued", "progress"),
                         ("pane_submitted", "completed"),
                         ("carrier_queued", "superseded")):
        for key in keys:
            rows.extend([
                {"event_type": "transmission", "emitter": "t", "fleet": "f",
                 "payload": {"msg_id": f"msg_{key}", "attempt_no": 1,
                             "carrier": "tmux", "destination": "worker", "state": state}},
                {"event_type": "task", "emitter": "t", "fleet": "f",
                 "payload": {"work_item_id": f"wi_{key}", "assignment_id": f"asg_{key}",
                             "event": event, "actor": "bot:f/worker"}},
            ])
    emit_batch(tmp_path, rows)
    # Unselected history must not encourage a whole event-kind traversal.
    emit_batch(tmp_path, [
        {"event_type": kind, "emitter": "t", "fleet": "f", "payload": payload}
        for number in range(100)
        for kind, payload in (
            ("transmission", {"msg_id": _lineage_id("msg", 1000 + number),
                              "attempt_no": 1, "carrier": "tmux", "destination": "worker",
                              "state": "carrier_queued"}),
            ("task", {"work_item_id": _lineage_id("wi", 1000 + number),
                      "assignment_id": _lineage_id("asg", 1000 + number), "event": "progress"}),
        )])
    original = view._ro_conn
    plans = {}
    class IndexedReader:
        def __init__(self, conn): self.conn = conn
        def execute(self, sql, parameters=()):
            index = ("idx_events_msg" if "AND event <> 'received'" in sql else
                     "idx_events_item" if "detail FROM events" in sql and "WHERE kind='task'" in sql else None)
            if index:
                plan = self.conn.execute("EXPLAIN QUERY PLAN " + sql, parameters).fetchall()
                assert any(f"USING INDEX {index} (" in row[3] for row in plan), [tuple(row) for row in plan]
                assert not any("idx_events_kind_seq" in row[3] for row in plan), plan
                plans[index] = plan
            return self.conn.execute(sql, parameters)
        def __getattr__(self, name): return getattr(self.conn, name)
    monkeypatch.setattr(view, "_ro_conn", lambda db: IndexedReader(original(db)))
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    assert body["state"] == "ok"
    threads = body["data"]["threads"]
    assert [t["work_item_id"] for t in threads] == [f"wi_{key}" for key in reversed(keys)]
    assert set(plans) == {"idx_events_msg", "idx_events_item"}
    for thread in threads:
        assert [e["event"] for e in thread["task_events"]] == ["progress", "completed", "superseded"]
        assert thread["terminal"] == "completed" and thread["delivered"]
        assert [x["event"] for x in thread["messages"][0]["tx"]] == [
            "carrier_queued", "pane_submitted", "carrier_queued"]
        assert thread["latest_seq"] == thread["task_events"][-1]["ingest_seq"]

def test_channel_projects_canonical_report_content_without_promoting_other_messages(tmp_path):
    from uuid import uuid4
    from claudlobby.report_payload import ReportPayload, encode_report_facts

    report = ReportPayload("completed", summary="Ready for review <please>",
        pr_url="https://github.com/example/project/pull/1", pr_role="authored",
        artifacts=("https://example.org/result", "s3://example/result"),
        issues=("https://github.com/example/project/issues/2",))
    for mode in ("full", "metadata"):
        root = tmp_path / mode
        initialize_plane(root)
        (root / "state/plane/capture.json").write_text(json.dumps({"*": mode}))
        facts = encode_report_facts(report, fleet="f", sender="bot:f/worker",
            recipient="bot:f/manager", msg_id="msg_" + uuid4().hex,
            event_ids=("ev_" + uuid4().hex, "ev_" + uuid4().hex),
            occurred_at="2026-10-10T00:00:00Z")
        emit_batch(root, list(facts), require_commit=True)
        response = TestClient(create_app(root, package=source_package())).get("/api/channel").json()
        message = response["data"]["threads"][0]["messages"][0]
        if mode == "full":
            assert message["body"] == report.to_body()
            assert message["body_words"] == report.summary
            assert message["report"] == dict(state="captured", status="completed", percent=None,
                pr_url=report.pr_url, pr_role="authored", artifacts=list(report.artifacts),
                issues=list(report.issues), skill=None)
        else:
            assert message["report"] == {"state": "withheld"}
        assert response["data"]["threads"][0]["terminal"] is None

    # An ordinary chat or foreign emitter must not become a typed result.
    for field, value in (("message_class", "chat"), ("emitter", "other-producer")):
        raw = json.loads(json.dumps(facts[0]))
        raw["event_id"] = "ev_" + uuid4().hex
        raw["payload"]["msg_id"] = "msg_" + uuid4().hex
        (raw["payload"] if field == "message_class" else raw)[field] = value
        emit_batch(tmp_path / "full", [raw], require_commit=True)
    rows = TestClient(create_app(tmp_path / "full", package=source_package())).get("/api/channel").json()
    messages = [m for t in rows["data"]["threads"] for m in t["messages"]]
    assert sum("report" in m for m in messages) == 1
    assert all(m["body_words"] == report.to_body() for m in messages if "report" not in m)

    failed = ReportPayload("failed", reason="Repository preparation needs attention")
    raw = json.loads(json.dumps(facts[0]))
    raw["event_id"] = "ev_" + uuid4().hex
    raw["payload"].update(msg_id="msg_" + uuid4().hex, body=failed.to_body())
    emit_batch(tmp_path / "full", [raw], require_commit=True)
    rows = TestClient(create_app(tmp_path / "full", package=source_package())).get("/api/channel").json()
    message = next(m for t in rows["data"]["threads"] for m in t["messages"]
                   if m["msg_id"] == raw["payload"]["msg_id"])
    assert message["body_words"] == failed.reason and message["report"]["status"] == "failed"


def test_channel_reads_an_unlinked_report_from_a_bot_as_its_summary(tmp_path):
    """`fleet reports submit` records a bot's typed report as an ordinary chat to its
    manager. The channel shows its summary and status, never the JSON envelope; the
    verbatim body stays in the payload. Only a bot's message is read this way."""
    from claudlobby.message_payload import MESSAGE_EMITTER
    from claudlobby.report_payload import ReportPayload

    initialize_plane(tmp_path)
    _full_capture(tmp_path)
    report = ReportPayload("completed", summary="Approved with 5 findings.")
    bodies = {"bot": report.to_body(), "human": report.to_body(),
              "draft": '{"format":"claudlobby.report","version":1,"status":"done"}'}
    senders = {"bot": "bot:f/reviewer", "human": "human:owner", "draft": "bot:f/reviewer"}
    emit_batch(tmp_path, [{"event_type": "communication", "emitter": MESSAGE_EMITTER, "fleet": "f",
                           "payload": {"msg_id": "msg_" + ch * 32, "sender": senders[name],
                                       "recipient": "bot:f/lead", "message_class": "chat",
                                       "body": bodies[name]}}
                          for name, ch in (("bot", "1"), ("human", "2"), ("draft", "3"))],
               require_commit=True)
    data = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()["data"]
    by_id = {m["msg_id"]: m for t in data["threads"] for m in t["messages"]}
    bot = by_id["msg_" + "1" * 32]
    assert bot["body"] == report.to_body()
    assert bot["body_words"] == "Approved with 5 findings."
    assert bot["report"] == dict(state="captured", status="completed", percent=None, pr_url=None,
                                 pr_role=None, artifacts=[], issues=[], skill=None)
    for other in ("2", "3"):
        message = by_id["msg_" + other * 32]
        assert "report" not in message
        assert message["body_words"] == message["body"]


def test_telegram_destination_resolves_to_name_never_raw_id(tmp_path):
    _seed_conversation(tmp_path)
    (tmp_path / "state" / "plane" / "channels.json").write_text(
        json.dumps({"-100999": "Engineering group"}))
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    notice = [m for t in body["data"]["threads"] for m in t["messages"]
              if m["message_class"] == "notice"][0]
    assert notice["recipient_short"] == "Engineering group"


@pytest.mark.parametrize("damaged", [b"{", b'{"-100999": "Caf\xe9"}', b"[" * 200_000],
                         ids=["no JSON", "no UTF-8", "nested too deep"])
def test_channel_names_that_cannot_be_read_cost_only_the_name(tmp_path, damaged):
    _seed_conversation(tmp_path)
    names = tmp_path / "state" / "plane" / "channels.json"
    client = TestClient(create_app(tmp_path, package=source_package()))

    def shown(moment):
        os.utime(names, (moment, moment))  # the names are read again when the file's time changes
        channel, task = client.get("/api/channel"), client.get(f"/api/tasks/wi_{H}?fleet=f")
        assert (channel.status_code, channel.json()["state"]) == (200, "ok")
        assert (task.status_code, task.json()["state"]) == (200, "ok")
        assert task.json()["data"]["task"]["task_id"] == f"wi_{H}"
        assert "-100999" not in channel.text + task.text
        return [m["recipient_short"] for t in channel.json()["data"]["threads"] for m in t["messages"]
                if m["message_class"] == "notice"]

    names.write_bytes(damaged)
    assert shown(1_000) == ["Telegram"]
    names.write_text(json.dumps({"-100999": "Engineering group"}))
    assert shown(2_000) == ["Engineering group"]


def test_unmapped_telegram_destination_is_generic_not_raw(tmp_path):
    _seed_conversation(tmp_path)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    notice = [m for t in body["data"]["threads"] for m in t["messages"]
              if m["message_class"] == "notice"][0]
    assert notice["recipient_short"] == "Telegram"    # never "-100999"


# ---------------------------------------------------------------------------
# Tasks + identities
# ---------------------------------------------------------------------------

def test_tasks_carry_status_and_attention(tmp_path):
    _seed_conversation(tmp_path)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/tasks").json()
    rows = body["data"]["tasks"]
    assert rows[0]["state"] == "completed"
    assert rows[0]["task_id"] == f"wi_{H}"
    assert rows[0]["attention"] is False
    assert rows[0]["current_assignment"] is None
    assert rows[0]["assignment_history"][0]["assignee_short"] == "ramanujan"


def test_identities_are_alias_first(tmp_path):
    _seed_conversation(tmp_path)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/identities").json()
    shorts = {i["short"] for i in body["data"]["identities"]}
    assert {"erlich", "ramanujan"} <= shorts


# ---------------------------------------------------------------------------
# SSE cursor semantics
# ---------------------------------------------------------------------------

def _first_sse_chunk(client, url):
    with client.stream("GET", url) as r:
        for line in r.iter_lines():
            if line.startswith("data:"):
                return json.loads(line[5:])
            if line.startswith(": ping"):
                return None


def test_stream_replays_rows_past_cursor(tmp_path):
    _seed_conversation(tmp_path)
    payload = _first_sse_chunk(TestClient(create_app(tmp_path, package=source_package())),
                               "/api/stream?cursor=0&once=1")
    assert payload is not None
    assert payload["rows"][0]["ingest_seq"] == 1
    assert payload["cursor"] >= len(payload["rows"])


def test_stream_at_head_pings_not_replays(tmp_path):
    _seed_conversation(tmp_path)
    from claudlobby.plane.db import connect, db_path
    conn = connect(db_path(tmp_path))
    head = conn.execute("SELECT MAX(ingest_seq) FROM ingest_ledger"
                        ).fetchone()[0]
    conn.close()
    payload = _first_sse_chunk(TestClient(create_app(tmp_path, package=source_package())),
                               f"/api/stream?cursor={head}&once=1")
    assert payload is None  # nothing to replay — a ping, never stale rows


# ---------------------------------------------------------------------------
# Gauntlet pins (8-reviewer round on the v1)
# ---------------------------------------------------------------------------

def _seed_one_sided(root, tagged_side):
    _full_capture(root)
    wi = "wi_" + "e" * 32
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "t", "fleet": "f",
         "payload": {"work_item_id": wi, "title": "One-sided tag",
                     "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
        {"event_type": "communication", "emitter": "t", "fleet": "f",
         "payload": {"msg_id": "msg_" + "e" * 32, "sender": "bot:f/mgr",
                     "recipient": "bot:f/w1", "message_class": "task_request",
                     "body": "do it",
                     **({"work_item_id": wi} if tagged_side == "dispatch"
                        else {})}},
        {"event_type": "communication", "emitter": "t", "fleet": "f",
         "payload": {"msg_id": "msg_" + "f" * 32, "sender": "bot:f/w1",
                     "recipient": "bot:f/mgr", "message_class": "report",
                     "reply_to_msg_id": "msg_" + "e" * 32, "body": "done",
                     **({"work_item_id": wi} if tagged_side == "reply"
                        else {})}},
    ])


@pytest.mark.parametrize("tagged_side", ["dispatch", "reply"])
def test_one_sided_work_item_still_one_thread(tmp_path, tagged_side):
    _seed_one_sided(tmp_path, tagged_side)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    threads = body["data"]["threads"]
    assert len(threads) == 1, f"{tagged_side}-tagged pair split the story"
    assert threads[0]["work_item_id"] == "wi_" + "e" * 32
    assert len(threads[0]["messages"]) == 2


def _lineage_id(kind, number):
    return f"{kind}_{number:032x}"


def _seed_reply_lineage(root, *, depth=1, padding=120):
    """A recent answer whose exact task-linked ancestors have old bodies."""
    _full_capture(root)
    initialize_plane(root)
    task = _lineage_id("wi", 1)
    rows = [{"event_type": "work_item", "emitter": "t", "fleet": "f",
             "payload": {"work_item_id": task, "title": "Recorded task",
                         "created_by": "bot:f/mgr", "workstream_id": "ws-test"}}]
    for number in range(depth):
        rows.append({"event_type": "communication", "emitter": "t", "fleet": "f",
            "payload": {"msg_id": _lineage_id("msg", number + 1),
                "sender": "human:operator" if number == 0 else "bot:f/mgr",
                "recipient": "bot:f/mgr" if number == 0 else "human:operator",
                "message_class": "chat" if number == 0 else "answer",
                "body": "HISTORIC BODY MUST NOT BE FETCHED",
                **({"work_item_id": task} if number == 0 else
                   {"reply_to_msg_id": _lineage_id("msg", number)})}})
    for number in range(padding):
        rows.append({"event_type": "communication", "emitter": "t", "fleet": "f",
            "payload": {"msg_id": _lineage_id("msg", 1000 + number),
                "sender": "bot:f/mgr", "recipient": "human:operator",
                "message_class": "chat", "body": "Unrelated ordinary conversation"}})
    answer = _lineage_id("msg", depth + 1)
    rows.append({"event_type": "communication", "emitter": "t", "fleet": "f",
        "payload": {"msg_id": answer, "sender": "bot:f/mgr",
                    "recipient": "human:operator", "message_class": "answer",
                    "body": "Recent answer", "reply_to_msg_id": _lineage_id("msg", depth)}})
    emit_batch(root, rows, require_commit=True)
    return task, answer


def _recent_answer(root, *, limit=120, fleet="f"):
    result = TestClient(create_app(root, package=source_package())).get(
        "/api/channel", params={"fleet": fleet, "limit": limit}).json()
    assert result["state"] == "ok", result
    thread = next(t for t in result["data"]["threads"]
                  if any(m["body"] == "Recent answer" for m in t["messages"]))
    return result, thread


@pytest.mark.parametrize("depth", [1, 3, 32])
def test_recent_reply_inherits_exact_outside_window_task_without_old_bodies(tmp_path, depth):
    task, answer = _seed_reply_lineage(tmp_path, depth=depth)
    result, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] == task
    assert thread["title"] == "Recorded task"
    assert [m["msg_id"] for m in thread["messages"]] == [answer]
    assert "HISTORIC BODY MUST NOT BE FETCHED" not in json.dumps(result)
    assert result["data"]["lineage"]["unresolved_threads"] == 0


def test_in_window_lineage_control_keeps_both_messages(tmp_path):
    task, answer = _seed_reply_lineage(tmp_path, padding=0)
    _, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] == task
    assert [m["msg_id"] for m in thread["messages"]] == [_lineage_id("msg", 1), answer]


@pytest.mark.parametrize("fault", ["missing", "cycle", "conflict", "foreign_host", "foreign_task_host", "wrong_fleet", "foreign_owner", "missing_task"])
def test_unresolved_reply_lineage_never_assigns_task(tmp_path, fault):
    import sqlite3
    from claudlobby.plane.db import db_file
    task, answer = _seed_reply_lineage(tmp_path)
    if fault in {"conflict", "wrong_fleet"}:
        emit_batch(tmp_path, [{"event_type": "work_item", "emitter": "t",
            "fleet": "g" if fault == "wrong_fleet" else "f",
            "payload": {"work_item_id": _lineage_id("wi", 2),
                        "title": "Must not inherit this unrelated task", "created_by": "bot:g/mgr",
                        "workstream_id": "ws-test"}}],
            require_commit=True)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        if fault == "missing":
            conn.execute("UPDATE communications SET reply_to_msg_id=? WHERE msg_id=?", (_lineage_id("msg", 9999), answer))
        elif fault == "cycle":
            conn.execute("UPDATE communications SET reply_to_msg_id=? WHERE msg_id=?", (answer, _lineage_id("msg", 1)))
        elif fault == "conflict":
            conn.execute("UPDATE communications SET work_item_id=? WHERE msg_id=?", (_lineage_id("wi", 2), answer))
        elif fault == "foreign_host":
            conn.execute("UPDATE communications SET host_uid=? WHERE msg_id=?", ("host_" + "f" * 32, _lineage_id("msg", 1)))
        elif fault == "foreign_task_host":
            conn.execute("UPDATE work_items SET host_uid=? WHERE work_item_id=?", ("host_" + "f" * 32, task))
        elif fault == "foreign_owner":
            conn.execute("UPDATE identity_registry SET parent_uid=? WHERE uid=(SELECT fleet_uid FROM work_items WHERE work_item_id=?)",
                         ("host_" + "f" * 32, task))
        elif fault == "wrong_fleet":
            conn.execute("UPDATE communications SET work_item_id=? WHERE msg_id=?", (_lineage_id("wi", 2), _lineage_id("msg", 1)))
        else:
            conn.execute("DELETE FROM work_items WHERE work_item_id=?", (task,))
    result, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] is None
    assert thread["task_events"] == [] and thread["title"] is None
    assert result["data"]["lineage"]["unresolved_threads"] >= 1
    assert "Must not inherit this unrelated task" not in json.dumps(result)


@pytest.mark.parametrize("sibling_task", [None, 2])
def test_incomplete_lineage_keeps_only_a_messages_own_valid_task(tmp_path, sibling_task):
    import sqlite3
    from claudlobby.plane.db import db_file
    task, answer = _seed_reply_lineage(tmp_path)
    sibling, missing = _lineage_id("msg", 5000), _lineage_id("msg", 9999)
    rows = [{"event_type": "communication", "emitter": "t", "fleet": "f",
             "payload": {"msg_id": sibling, "sender": "bot:f/mgr",
                         "recipient": "human:operator", "message_class": "answer",
                         "body": "Untagged sibling"}}]
    if sibling_task:
        rows.insert(0, {"event_type": "work_item", "emitter": "t", "fleet": "f",
            "payload": {"work_item_id": _lineage_id("wi", sibling_task),
                        "title": "Other task", "created_by": "bot:f/mgr", "workstream_id": "ws-test"}})
    emit_batch(tmp_path, rows, require_commit=True)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        conn.execute("UPDATE communications SET reply_to_msg_id=?,work_item_id=? WHERE msg_id=?",
                     (missing, task, answer))
        conn.execute("UPDATE communications SET reply_to_msg_id=?,work_item_id=? WHERE msg_id=?",
                     (missing, sibling_task and _lineage_id("wi", sibling_task), sibling))
    result, thread = _recent_answer(tmp_path)
    other = next(t for t in result["data"]["threads"]
                 if any(m["msg_id"] == sibling for m in t["messages"]))
    assert other["work_item_id"] is None
    assert result["data"]["lineage"]["unresolved_threads"] == 1
    if sibling_task:
        # Contradictory siblings stay fail-closed: neither direct tag is trusted.
        assert thread["work_item_id"] is None
        assert result["data"]["lineage"]["reasons"] == {"conflicting_tasks": 1}
    else:
        assert thread["work_item_id"] == task and thread["title"] == "Recorded task"
        assert [m["msg_id"] for m in thread["messages"]] == [answer]
        assert result["data"]["lineage"]["reasons"] == {"missing_parent": 1}


@pytest.mark.parametrize("incomplete", [False, True])
def test_reply_lineage_emitting_fleet_cannot_authorize_task(tmp_path, incomplete):
    import sqlite3
    from claudlobby.plane.db import db_file
    _, answer = _seed_reply_lineage(tmp_path)
    task = _lineage_id("wi", 2)
    emit_batch(tmp_path, [{"event_type": "work_item", "emitter": "t", "fleet": "g",
        "payload": {"work_item_id": task, "title": "Unrelated emitting-fleet task",
                    "created_by": "bot:g/mgr", "workstream_id": "ws-test"}}], require_commit=True)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        # Both recorded parties remain in f. Only the emitting fleet matches g.
        conn.execute("UPDATE communications SET fleet_uid=(SELECT fleet_uid FROM work_items WHERE work_item_id=?)",
                     (task,))
        tagged = answer if incomplete else _lineage_id("msg", 1)
        conn.execute("UPDATE communications SET work_item_id=? WHERE msg_id=?", (task, tagged))
        if incomplete:
            conn.execute("UPDATE communications SET reply_to_msg_id=? WHERE msg_id=?",
                         (_lineage_id("msg", 9999), answer))
    result, thread = _recent_answer(tmp_path, fleet="g")
    assert thread["work_item_id"] is None
    assert thread["title"] is None and thread["task_events"] == []
    assert "Unrelated emitting-fleet task" not in json.dumps(result)
    assert result["data"]["lineage"]["unresolved_threads"] >= 1


def test_reply_lineage_hop_exhaustion_is_bounded_and_unlinked(tmp_path):
    _seed_reply_lineage(tmp_path, depth=33)
    result, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] is None
    assert result["data"]["lineage"]["reasons"]["hop_limit"] == 1


def test_reply_lineage_unique_lookup_budget_does_not_guess(tmp_path, monkeypatch):
    from claudlobby.plane import view
    monkeypatch.setattr(view, "_CHANNEL_LINEAGE_ANCESTORS", 2, raising=False)
    _seed_reply_lineage(tmp_path, depth=3)
    result, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] is None
    assert result["data"]["lineage"]["ancestor_lookups"] == 2
    assert result["data"]["lineage"]["reasons"]["lookup_limit"] == 1


@pytest.mark.parametrize("room", ["engineering", "data"])
def test_outside_window_reply_keeps_legitimate_cross_fleet_task_owner(tmp_path, room):
    import sqlite3
    from claudlobby.plane.db import db_file
    _seed_cross_fleet(tmp_path)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        conn.execute("DELETE FROM communications WHERE msg_id=?", ("msg_" + "d" * 32,))
        conn.execute("UPDATE communications SET work_item_id=NULL,body='Recent answer' WHERE msg_id=?", ("msg_" + "f" * 32,))
    result, thread = _recent_answer(tmp_path, limit=1, fleet=room)
    assert thread["work_item_id"] == "wi_" + "e" * 32
    assert thread["cross_fleet"] is True
    assert thread["messages"][0]["sender_short"] == "data/worker"
    assert thread["messages"][0]["recipient_short"] == "engineering/lead"
    assert result["data"]["lineage"]["unresolved_threads"] == 0


def test_reply_lineage_metadata_queries_are_indexed_batched_and_body_free(tmp_path, monkeypatch):
    from claudlobby.plane import view
    _seed_reply_lineage(tmp_path, depth=3, padding=500)
    original = view._ro_conn
    queries = []
    class BoundedReader:
        def __init__(self, conn): self.conn = conn
        def execute(self, sql, parameters=()):
            if "s.parent_uid AS sender_fleet_uid" in sql:
                assert len(parameters) <= 400
                assert "body" not in sql.partition("FROM")[0]
                plan = self.conn.execute("EXPLAIN QUERY PLAN " + sql, parameters).fetchall()
                assert any("SEARCH c USING INDEX" in row[3] for row in plan)
                assert not any("SCAN c" in row[3] for row in plan)
                queries.append(sql)
            return self.conn.execute(sql, parameters)
        def __getattr__(self, name): return getattr(self.conn, name)
    monkeypatch.setattr(view, "_ro_conn", lambda db: BoundedReader(original(db)))
    result, thread = _recent_answer(tmp_path, limit=500)
    assert thread["work_item_id"] == _lineage_id("wi", 1)
    assert queries and "HISTORIC BODY MUST NOT BE FETCHED" not in json.dumps(result)


def test_reply_lineage_does_not_infer_task_from_body_or_actor_alias(tmp_path):
    import sqlite3
    from claudlobby.plane.db import db_file
    task, answer = _seed_reply_lineage(tmp_path)
    with sqlite3.connect(db_file(tmp_path)) as conn:
        conn.execute("UPDATE communications SET reply_to_msg_id=NULL,body=? WHERE msg_id=?",
                     (json.dumps({"work_item_id": task, "sender": "bot:f/mgr"}), answer))
    result = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel?limit=1&fleet=f").json()
    assert result["data"]["threads"][0]["work_item_id"] is None
    assert result["data"]["lineage"]["unresolved_threads"] == 0


def test_reply_lineage_read_preserves_database_bytes(tmp_path):
    import hashlib
    from claudlobby.plane.db import db_file
    _seed_reply_lineage(tmp_path)
    before = hashlib.sha256(db_file(tmp_path).read_bytes()).hexdigest()
    _recent_answer(tmp_path)
    assert hashlib.sha256(db_file(tmp_path).read_bytes()).hexdigest() == before


def test_channel_reply_lineage_and_provenance_share_snapshot(tmp_path, monkeypatch):
    import sqlite3
    from claudlobby.plane import view
    from claudlobby.plane.db import db_file
    task, _ = _seed_reply_lineage(tmp_path)
    with sqlite3.connect(db_file(tmp_path)) as conn: conn.execute("PRAGMA journal_mode=WAL")
    original = view._fetch_channel
    heads = []
    def concurrent(conn, *args):
        assert conn.in_transaction
        heads.append(conn.execute("SELECT MAX(ingest_seq) FROM ingest_ledger").fetchone()[0])
        with sqlite3.connect(db_file(tmp_path)) as writer:
            writer.execute("UPDATE communications SET work_item_id=NULL WHERE msg_id=?", (_lineage_id("msg", 1),))
            writer.execute("UPDATE work_items SET title='later title' WHERE work_item_id=?", (task,))
            writer.execute("INSERT INTO ingest_ledger(event_id,family,ingested_at) VALUES('later','events','later')")
        return original(conn, *args)
    monkeypatch.setattr(view, "_fetch_channel", concurrent)
    result, thread = _recent_answer(tmp_path)
    assert thread["work_item_id"] == task and thread["title"] == "Recorded task"
    assert result["provenance"]["last_ingest_seq"] == heads[0]


def test_terminal_stamp_is_first_terminal_monotone(tmp_path):
    """The reducer's rule: a late terminal never rewrites — the channel must
    agree with TASK_STATUS_SQL (the client copy took the LAST terminal and
    forked live; gauntlet)."""
    _seed_conversation(tmp_path)
    emit_batch(tmp_path, [
        {"event_type": "task", "emitter": "t", "fleet": "f",
         "payload": {"event": "superseded", "work_item_id": f"wi_{H}",
                     "assignment_id": f"asg_{H}"}}])
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()
    t = [x for x in body["data"]["threads"]
         if x["work_item_id"] == f"wi_{H}"][0]
    assert t["terminal"] == "completed"  # first terminal wins, always


def test_body_words_strips_real_door_shapes():
    from claudlobby.plane.view import body_words
    d = ("[BOTCOMMAND] erlich | task | Review the thing carefully"
         " | repo:Example-Org/huntress | priority:high | task:t-123-abcd")
    assert body_words(d) == "Review the thing carefully"
    r = ("[BOTREPORT] jian-yang | completed | Approve on #2073"
         " | progress:100 | pr:https://github.com/x/y/pull/1 | task:t-1-ffff")
    assert body_words(r) == "Approve on #2073"
    assert body_words("plain words, no framing") == "plain words, no framing"
    assert body_words("keep | this: colon | prose") is not None
    assert body_words(None) is None
    assert body_words("[BOTCOMMAND]\n | | Two lines\nof it |a:1\n| b:2 \n") == "Two lines\nof it"
    assert body_words("| a:1") == "| a:1", "a text that is all framing stays"


@pytest.mark.parametrize("start, end", [("a", "b"), ("| k:", "\nx"), ("[BOTCOMMAND]", ""), ("[BOTCOMMAND]|", "\nx")])
def test_a_long_text_costs_time_in_step_with_its_length(start, end):
    """A run of spaces this long took minutes, and nothing else in the process ran meanwhile."""
    from claudlobby.plane.view import body_words
    text = start + " " * 400_000 + end
    before = time.process_time()
    assert body_words(text) == text.strip()
    assert time.process_time() - before < 5


def test_tasks_restriction_matches_unrestricted_derivation(tmp_path):
    """Lifecycle comes from the Task reducer; current-assignment attention
    remains the one SQL arm projection."""
    import sqlite3 as _sq

    from claudlobby.plane import view
    from claudlobby.plane.queries import ATTENTION_SQL as A
    from claudlobby.plane.queries import attention_params
    from claudlobby.task_state import read_tasks

    _seed_conversation(tmp_path)
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/tasks").json()
    conn = _sq.connect(tmp_path / "state" / "plane" / "plane.db")
    conn.row_factory = _sq.Row
    fleet_uid = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet' AND alias='f'").fetchone()[0]
    lifecycle = {task.task_id: task.state for task in read_tasks(conn, fleet_uid=fleet_uid).tasks}
    unrestricted_att = {r[0] for r in conn.execute(
        A, attention_params(view._now_iso()))}
    conn.close()
    for r in body["data"]["tasks"]:
        assert r["state"] == lifecycle[r["task_id"]]
        aid = r["current_assignment"]["assignment_id"] if r["current_assignment"] else None
        assert r["attention"] == (aid in unrestricted_att)


def test_one_teams_unreadable_record_hides_only_its_own_tasks(tmp_path):
    """The view of every team still answers, and says which tasks it could not read; that team's own view says
    that it cannot be read at all."""
    initialize_plane(tmp_path)
    mine, other = f"wi_{'1' * 32}", f"wi_{'2' * 32}"
    emit_batch(tmp_path, [{"event_type": "work_item", "emitter": "t", "fleet": fleet, "payload": {
        "work_item_id": task, "title": title, "workstream_id": "ws-test", "created_by": f"bot:{fleet}/lead"}}
        for fleet, task, title in (("example", mine, "List the hours"), ("another", other, "Pick a plan"))])
    client = TestClient(create_app(tmp_path, package=source_package()))
    cards = lambda: {card["task_id"]: card for card in client.get("/api/tasks").json()["data"]["tasks"]}  # noqa: E731
    assert {task: card["title"] for task, card in cards().items()} == {mine: "List the hours", other: "Pick a plan"}
    unreadable = lambda fleet: {"event_type": "system", "emitter": "claudlobby.tasks.v1", "fleet": fleet, "payload": {  # noqa: E731
        "event": "task_moved", "subject_kind": "fleet", "subject": fleet, "data": {"task_id": "not a move"}}}
    emit_batch(tmp_path, [unreadable("example")])
    assert cards()[other]["title"] == "Pick a plan"
    assert (cards()[mine]["state"], cards()[mine]["resolved"], cards()[mine]["attention"]) == (None, False, True)
    assert [(issue["code"], issue.get("fleet")) for issue in client.get("/api/tasks").json()["data"]["issues"]] == [
        ("unreadable_team", "example"), ("unresolved_task", None)]
    strip = client.get("/api/overview").json()["data"]
    row, beside = ({fleet["alias"]: fleet for fleet in strip["fleets"]}[name] for name in ("example", "another"))
    assert (row["attention"], row["overdue"], row["attention_truncated"]) == (None, None, True)
    assert "cannot be read" in row["attention_reason"]
    assert (type(beside["attention"]), beside["attention_reason"]) == (int, None)
    assert (strip["totals"]["attention"], strip["totals"]["overdue"]) == (None, None), "a part is not the whole"
    assert client.get("/api/tasks?fleet=example").json()["state"] == "unreadable"
    assert client.get("/api/tasks?fleet=another").json()["state"] == "ok"
    emit_batch(tmp_path, [unreadable("another")])
    assert client.get("/api/tasks").json()["state"] == "unreadable", "with no team left to show it is no longer a list"


def test_a_whole_page_of_an_unreadable_teams_tasks_leads_on_to_the_other_teams(tmp_path):
    initialize_plane(tmp_path)
    emit_batch(tmp_path, [{"event_type": "work_item", "emitter": "t", "fleet": fleet, "payload": {
        "work_item_id": f"wi_{number:032x}", "title": fleet, "workstream_id": "ws-test",
        "created_by": f"bot:{fleet}/lead"}} for number, fleet in enumerate(["another"] + ["example"] * 200, 1)])
    emit_batch(tmp_path, [{"event_type": "system", "emitter": "claudlobby.tasks.v1", "fleet": "example", "payload": {
        "event": "task_moved", "subject_kind": "fleet", "subject": "example", "data": {"task_id": "not a move"}}}])
    client = TestClient(create_app(tmp_path, package=source_package()))
    page = client.get("/api/tasks").json()
    assert (page["state"], page["data"]["truncated"]) == ("ok", True)
    assert [task["state"] for task in page["data"]["tasks"]] == [None] * 200
    assert (page["data"]["issues"][0]["code"], page["data"]["issues"][0]["fleet"]) == ("unreadable_team", "example")
    older = client.get("/api/tasks", params={"cursor": page["data"]["task_page"]["next_cursor"]}).json()
    assert [task["title"] for task in older["data"]["tasks"]] == ["another"]


def test_spool_count_excludes_quarantine_and_sidecars(tmp_path):
    _seed_conversation(tmp_path)
    spool = tmp_path / "state" / "plane" / "spool"
    spool.mkdir(parents=True, exist_ok=True)
    (spool / "ev_a.json").write_text('{"spooled_at": "2026-01-01T00:00:00"}')
    q = spool / "quarantine"
    q.mkdir()
    (q / "ev_b.json").write_text("{}")
    (q / "ev_b.json.reason").write_text("poison")
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/summary").json()
    assert body["data"]["spool_files"] == 1  # pending only, doctor's number
    assert body["data"]["spool_oldest_at"] == "2026-01-01T00:00:00"


def test_summary_honors_plane_socket_override(tmp_path, monkeypatch):
    _seed_conversation(tmp_path)
    override = tmp_path / "elsewhere.sock"
    override.write_text("")  # present (a stale FILE — liveness must not lie)
    monkeypatch.setenv("PLANE_SOCKET", str(override))
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/summary").json()
    assert body["data"]["ingest_socket_present"] is True
    assert body["data"]["daemon_serving"] is False  # probe, not presence


def test_healthz_ok_is_one_envelope_with_summary(tmp_path, monkeypatch):
    _seed_conversation(tmp_path)
    from claudlobby.plane import view
    queries = []
    original_connect = view._ro_conn
    def traced_connect(db):
        conn = original_connect(db)
        conn.set_trace_callback(queries.append)
        return conn
    monkeypatch.setattr(view, "_ro_conn", traced_connect)
    client = TestClient(create_app(tmp_path, package=source_package()))
    r = client.get("/healthz")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["counts"] is None and data["counts_state"] == "not_counted"
    summary = client.get("/api/summary").json()
    assert summary["state"] == "ok"
    assert summary["data"]["counts"] is None and summary["data"]["counts_state"] == "not_counted"
    assert not any("COUNT(" in query.upper() for query in queries)
    from claudlobby.plane.migrations import SCHEMA_USER_VERSION
    assert data["schema_user_version"] == SCHEMA_USER_VERSION
    assert "counts" in data and "spool_files" in data
    assert "corrective" in data


@pytest.mark.parametrize("path", ["/", "/index.html", "/app.js", "/style.css", "/owner-entry.html", "/plane/ui",
                                  "/favicon.ico", "/docs", "/openapi.json", "/api/summary/", "/healthz/"])
def test_no_address_answers_a_page_or_a_redirect(tmp_path, path):
    """The daemon answers reads only: every other address is the same plain 404."""
    client = TestClient(create_app(tmp_path, package=source_package()))
    result = client.get(path, follow_redirects=False)
    assert result.status_code == 404 and result.json() == {"detail": "Not Found"}


def test_only_reads_are_registered(tmp_path):
    app = create_app(tmp_path, package=source_package())
    assert {route.path for route in app.routes if not route.path.startswith("/api/")} == {"/healthz"}
    assert all(route.methods == {"GET"} for route in app.routes)


def test_stream_defaults_to_head_never_replays(tmp_path):
    """Gauntlet consensus (3 reviewers, measured): a cursor-less connect used
    to replay the ENTIRE ledger per viewer per reconnect."""
    _seed_conversation(tmp_path)
    payload = _first_sse_chunk(TestClient(create_app(tmp_path, package=source_package())),
                               "/api/stream?once=1")
    assert payload is None  # at head: a ping, never a replay


def test_stream_honors_last_event_id(tmp_path):
    _seed_conversation(tmp_path)
    client = TestClient(create_app(tmp_path, package=source_package()))
    with client.stream("GET", "/api/stream?once=1",
                       headers={"Last-Event-ID": "1"}) as r:
        payload = None
        for line in r.iter_lines():
            if line.startswith("data:"):
                payload = json.loads(line[5:])
                break
            if line.startswith(": ping"):
                break
    assert payload is not None
    assert payload["rows"][0]["ingest_seq"] == 2  # resumed AFTER the id


# ---------------------------------------------------------------------------
# The fleet DIMENSION (U1/U4, #1467): two fleets on one host.
# ---------------------------------------------------------------------------

def _seed_twins(root: Path) -> None:
    """Two fleets, each with a manager and a worker BOTH named `one`/`mgr`
    (the #526 collision class), one assignment each, one human notice."""
    _full_capture(root)
    for fleet, h in (("engineering", "a"), ("data", "b")):
        mgr, worker = f"bot:{fleet}/mgr", f"bot:{fleet}/one"
        initialize_plane(root)
        emit_batch(root, [
            {"event_type": "work_item", "emitter": "t", "fleet": fleet,
             "payload": {"work_item_id": "wi_" + h * 32,
                         "title": f"work for {fleet}", "created_by": mgr, "workstream_id": "ws-test"}},
            {"event_type": "assignment", "emitter": "t", "fleet": fleet,
             "payload": {"assignment_id": "asg_" + h * 32,
                         "work_item_id": "wi_" + h * 32,
                         "assignee": worker, "assigned_by": mgr,
                         "dispatch_msg_id": "msg_" + h * 32}},
            {"event_type": "communication", "emitter": "t", "fleet": fleet,
             "payload": {"msg_id": "msg_" + h * 32, "sender": mgr,
                         "recipient": worker, "message_class": "task_request",
                         "command_type": "task", "body": f"go {fleet}"}},
        ])
    emit_batch(root, [{
        "event_type": "communication", "emitter": "t", "fleet": "data",
        "payload": {"msg_id": "msg_" + "c" * 32, "sender": "human:chris",
                    "recipient": "bot:data/mgr", "message_class": "chat",
                    "body": "hi data"}}])


def test_fleets_door_lists_registry_fleets_beyond_the_rail_window(tmp_path):
    """U1: the fleet list comes from the registry's fleet identities, NOT
    the roster rail's LIMIT-200 last-seen window — 300 newer identities
    push the quiet fleet out of the rail, and its tab must survive."""
    _seed_twins(tmp_path)
    emit_batch(tmp_path, [{
        "event_type": "communication", "emitter": "t", "fleet": "engineering",
        "payload": {"msg_id": "msg_" + f"{i:032x}",
                    "sender": f"bot:engineering/x{i}",
                    "recipient": "bot:engineering/mgr",
                    "message_class": "chat", "body": "noise"}}
        for i in range(300)])
    # a host-job sentinel is not a fleet
    emit_batch(tmp_path, [{
        "event_type": "metric_sample", "emitter": "probe", "fleet": "_host",
        "payload": {"subject_kind": "host", "subject": "h1",
                    "metric": "host.job_ran", "value": 1}}])
    client = TestClient(create_app(tmp_path, package=source_package()))
    rail = client.get("/api/identities").json()["data"]["identities"]
    rail_fleets = {r["alias"] for r in rail if r["kind"] == "fleet"}
    assert "data" not in rail_fleets           # the window dropped it (premise)
    fl = client.get("/api/fleets").json()
    assert fl["state"] == "ok"
    assert [f["alias"] for f in fl["data"]["fleets"]] == ["data", "engineering"]
    by = {f["alias"]: f for f in fl["data"]["fleets"]}
    assert by["data"]["bots"] == 2 and by["engineering"]["bots"] == 302
    assert fl["data"]["default"] == "engineering"   # its room moved last


def test_fleets_default_is_the_room_that_moved_last(tmp_path):
    """The first-visit tab: the fleet whose room (sent BY it or TO it)
    carries the newest message — data's human notice landed last."""
    _seed_twins(tmp_path)
    fl = TestClient(create_app(tmp_path, package=source_package())).get("/api/fleets").json()["data"]
    assert fl["default"] == "data"
    # silence everywhere: alphabetical, and an empty plane has no default
    empty = tmp_path / "empty"
    _full_capture(empty)
    initialize_plane(empty)
    emit_batch(empty, [{"event_type": "metric_sample", "emitter": "p",
                        "fleet": "zeta", "payload": {
                            "subject_kind": "host", "subject": "h",
                            "metric": "host.job_ran", "value": 1}},
                       {"event_type": "metric_sample", "emitter": "p",
                        "fleet": "alpha", "payload": {
                            "subject_kind": "host", "subject": "h",
                            "metric": "host.job_ran", "value": 1}}])
    fl = TestClient(create_app(empty, package=source_package())).get("/api/fleets").json()["data"]
    assert fl["default"] == "alpha"
    assert all(f["last_comm_at"] is None for f in fl["fleets"])


def test_tasks_and_identities_follow_the_fleet_and_qualify_twins(tmp_path):
    """The board scopes by work ownership, and the host read labels twins fleet/name
    through inventory's ONE rule."""
    _seed_twins(tmp_path)
    client = TestClient(create_app(tmp_path, package=source_package()))
    eng = client.get("/api/tasks?fleet=engineering").json()["data"]
    assert [a["title"] for a in eng["tasks"]] == ["work for engineering"]
    assert eng["tasks"][0]["current_assignment"]["assignee_short"] == "one"
    host = client.get("/api/tasks").json()["data"]["tasks"]
    assert sorted(a["current_assignment"]["assignee_short"] for a in host) == [
        "data/one", "engineering/one"]
    # a fleet the plane holds no identity for is a typed refusal naming the
    # fleets it does hold — never a healthy empty room (plane-lookup's rule)
    none = client.get("/api/tasks?fleet=nonexistent").json()
    assert none["state"] == "unknown" and "data" not in none
    assert "data, engineering" in none["remediation"]
    # a name built from LIKE metacharacters is simply not a fleet — it can
    # neither absorb another's bots nor pass as one
    assert client.get("/api/tasks?fleet=e_gineering").json()["state"] == "unknown"
    # an empty axis is the host-wide read on every route, not a refusal
    assert len(client.get("/api/tasks?fleet=").json()["data"]["tasks"]) == 2

    data = client.get("/api/identities?fleet=data").json()["data"]["identities"]
    aliases = {r["alias"] for r in data}
    assert aliases == {"data", "bot:data/mgr", "bot:data/one", "human:chris"}
    assert all(r["short"] in ("data", "mgr", "one", "chris") for r in data)
    rail = client.get("/api/identities").json()["data"]["identities"]
    shorts = {r["alias"]: r["short"] for r in rail}
    assert shorts["bot:data/one"] == "data/one"
    assert shorts["bot:engineering/one"] == "engineering/one"
    assert shorts["human:chris"] == "chris"       # never fleet-qualified


# ---------------------------------------------------------------------------
# Identity keeps its fleet (U2) + the overview strip (U3), #1467
# ---------------------------------------------------------------------------

PAST, FUTURE = "2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"


def _seed_cross_fleet(root: Path) -> None:
    """The room suite's cross-fleet conversation (eng lead -> data worker,
    the data -> eng report) plus one INTRA-fleet eng thread."""
    _full_capture(root)
    wi = "wi_" + "e" * 32
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "t", "fleet": "engineering",
         "payload": {"work_item_id": wi, "title": "cross",
                     "created_by": "bot:engineering/lead", "workstream_id": "ws-test"}},
        {"event_type": "communication", "emitter": "t", "fleet": "engineering",
         "payload": {"msg_id": "msg_" + "e" * 32,
                     "sender": "bot:engineering/lead",
                     "recipient": "bot:data/worker",
                     "message_class": "task_request", "work_item_id": wi,
                     "body": "the ask"}},
        {"event_type": "communication", "emitter": "t", "fleet": "data",
         "payload": {"msg_id": "msg_" + "f" * 32, "sender": "bot:data/worker",
                     "recipient": "bot:engineering/lead",
                     "message_class": "report", "work_item_id": wi,
                     "reply_to_msg_id": "msg_" + "e" * 32,
                     "body": "the answer"}},
        {"event_type": "communication", "emitter": "t", "fleet": "engineering",
         "payload": {"msg_id": "msg_" + "d" * 32,
                     "sender": "bot:engineering/lead",
                     "recipient": "bot:engineering/solo",
                     "message_class": "chat", "body": "intra"}},
    ])


def _threads(client: TestClient, fleet: str | None = None) -> dict:
    url = "/api/channel" + (f"?fleet={fleet}" if fleet else "")
    env = client.get(url).json()
    assert env["state"] == "ok", env
    return {t["key"]: t for t in env["data"]["threads"]}


def test_channel_stamps_fleets_and_marks_cross_fleet_threads(tmp_path):
    """U2a: every message carries sender_fleet / recipient_fleet (the room
    query's two facts — fleet_uid <-> the registry, 0004's virtual column)
    and `cross_fleet` when they differ; a cross-fleet thread is marked
    and renders `eng/lead -> data/worker` in EVERY room, while an intra-
    fleet thread keeps short names in its own room."""
    _seed_cross_fleet(tmp_path)
    client = TestClient(create_app(tmp_path, package=source_package()))
    for room in ("engineering", "data", None):
        x = _threads(client, room)["wi_" + "e" * 32]
        assert x["cross_fleet"] is True, room
        ask, answer = x["messages"]
        assert (ask["sender_fleet"], ask["recipient_fleet"],
                ask["cross_fleet"]) == ("engineering", "data", True)
        assert (f"{ask['sender_short']} -> {ask['recipient_short']}"
                == "engineering/lead -> data/worker"), room
        assert (answer["sender_short"], answer["recipient_short"]) == (
            "data/worker", "engineering/lead"), room
        assert "fleet_uid" not in ask      # identifiers stay off the story
    intra = _threads(client, "engineering")["chain:msg_" + "d" * 32]
    assert intra["cross_fleet"] is False
    m = intra["messages"][0]
    assert (m["sender_fleet"], m["recipient_fleet"]) == ("engineering",
                                                          "engineering")
    assert (m["sender_short"], m["recipient_short"]) == ("lead", "solo")
    # the host-wide read on a two-fleet host qualifies EVERY bot, the
    # intra-fleet pair included: a bare name among qualified ones could
    # not say whether it is unique or simply un-fleeted (U, #1467)
    m = _threads(client)["chain:msg_" + "d" * 32]["messages"][0]
    assert (m["sender_short"], m["recipient_short"]) == ("engineering/lead",
                                                          "engineering/solo")
    # the data room's cross-fleet thread must not show only its own half
    assert len(_threads(client, "data")["wi_" + "e" * 32]["messages"]) == 2


def _seed_twins_with_deadlines(root: Path) -> None:
    """`_seed_twins`, with a PAST deadline on engineering's assignment (an
    overdue, attention-class row) and a future one on data's, an id'd
    source_ref on engineering's (only an id'd dispatch can orphan), a
    report in data's room, and a heartbeat per twin."""
    _full_capture(root)
    for fleet, h, due, state in (("engineering", "a", PAST, "BUSY"),
                                 ("data", "b", FUTURE, "IDLE")):
        mgr, worker = f"bot:{fleet}/mgr", f"bot:{fleet}/one"
        asg = {"event_type": "assignment", "emitter": "t", "fleet": fleet,
               "payload": {"assignment_id": "asg_" + h * 32,
                           "work_item_id": "wi_" + h * 32,
                           "assignee": worker, "assigned_by": mgr,
                           "dispatch_msg_id": "msg_" + h * 32,
                           "expected_by": due}}
        if fleet == "engineering":
            asg["source_ref"] = "dispatch-log:t-1-aaaa"
        initialize_plane(root)
        emit_batch(root, [
            {"event_type": "work_item", "emitter": "t", "fleet": fleet,
             "payload": {"work_item_id": "wi_" + h * 32,
                         "title": f"work for {fleet}", "created_by": mgr, "workstream_id": "ws-test"}},
            asg,
            {"event_type": "communication", "emitter": "t", "fleet": fleet,
             "payload": {"msg_id": "msg_" + h * 32, "sender": mgr,
                         "recipient": worker, "message_class": "task_request",
                         "command_type": "task", "body": f"go {fleet}"}},
            {"event_type": "metric_sample", "emitter": "keepalive",
             "fleet": fleet,
             "payload": {"subject_kind": "bot_instance", "subject": worker,
                         "metric": "bot.heartbeat",
                         "value": {"state": state, "marker_age_s": 3}}}])
    emit_batch(root, [{
        "event_type": "communication", "emitter": "t", "fleet": "data",
        "payload": {"msg_id": "msg_" + "c" * 32, "sender": "bot:data/one",
                    "recipient": "bot:data/mgr", "message_class": "report",
                    "body": "done data"}}])


def test_all_tab_never_collapses_twins_in_channel_attention_or_search(tmp_path):
    """U2b/c — the grid suite's twin pin, extended: same-named bots on two
    fleets are two cards in the attention queue, two threads in the
    channel and two senders in search under `all`, every one labeled
    `fleet/name` through inventory's ONE rule; in its own room a twin
    stays bare, and twins are NOT cross-fleet (each thread is intra)."""
    _seed_twins_with_deadlines(tmp_path)
    # data's row needs attention too: a dispatch whose only transmission
    # never activated (the trouble arm, not the deadline arm)
    emit_batch(tmp_path, [{
        "event_type": "transmission", "emitter": "t", "fleet": "data",
        "payload": {"msg_id": "msg_" + "b" * 32, "attempt_no": 1,
                    "carrier": "tmux", "destination": "one",
                    "state": "failed"}}])
    client = TestClient(create_app(tmp_path, package=source_package()))
    host = client.get("/api/tasks").json()["data"]
    attn = sorted(a["current_assignment"]["assignee_short"] for a in host["tasks"]
                  if a["attention"])
    assert attn == ["data/one", "engineering/one"]     # two cards, never one
    assert host["attention_count"] == 2
    threads = _threads(client)
    who = sorted(f"{m['sender_short']} -> {m['recipient_short']}"
                 for t in threads.values() for m in t["messages"]
                 if m["message_class"] == "task_request")
    assert who == ["data/mgr -> data/one", "engineering/mgr -> engineering/one"]
    assert all(t["cross_fleet"] is False for t in threads.values())
    eng = _threads(client, "engineering")
    assert {m["sender_short"] for t in eng.values() for m in t["messages"]} \
        == {"mgr"}
    hits = client.get("/api/search?q=go").json()["data"]["results"]
    assert sorted(h["sender_short"] for h in hits) == ["data/mgr",
                                                       "engineering/mgr"]
    room = client.get("/api/search?q=go&fleet=data").json()["data"]["results"]
    assert [h["sender_short"] for h in room] == ["mgr"]
    none = client.get("/api/channel?fleet=nonexistent").json()
    assert none["state"] == "unknown" and "nonexistent" in none["remediation"]


class _TwinSampler:
    available = True

    def __init__(self, panes=None):
        self._panes = panes if panes is not None else [
            {"fleet": "engineering", "bot": "one", "status": "up"},
            {"fleet": "data", "bot": "one", "status": "up"},
            {"fleet": "data", "bot": "two", "status": "down"}]

    def snapshot(self):
        return {"panes": list(self._panes), "sampler_running": True}

    def start(self):
        pass

    async def stop(self):
        pass


def test_overview_is_one_row_per_fleet_plus_the_host(tmp_path, monkeypatch):
    """U3: every figure on a fleet card is a plane fact through the door
    that defines it — presence scoped like the panel, the open set through
    OPEN_ASSIGNMENTS_AT_SQL, attention/overdue through ATTENTION_SQL with
    the fleet's assignees appended, reports on the room axis, capture via
    the ONE rule — and a figure whose source is missing is None with a
    reason, never a zero (orphan-ness needs the bot's directory)."""
    _seed_twins_with_deadlines(tmp_path)
    from claudlobby.plane import view
    queries = []
    original_connect = view._ro_conn
    def traced_connect(db):
        conn = original_connect(db)
        conn.set_trace_callback(queries.append)
        return conn
    monkeypatch.setattr(view, "_ro_conn", traced_connect)
    package = replace(source_package(), source_revision="b" * 40)
    client = TestClient(create_app(tmp_path, sampler=_TwinSampler(), package=package))
    ov = client.get("/api/overview").json()
    assert not any("COUNT(" in query.upper() and "INGEST_LEDGER" in query.upper()
                   for query in queries)
    assert ov["state"] == "ok", ov
    rows = {r["alias"]: r for r in ov["data"]["fleets"]}
    assert sorted(rows) == ["data", "engineering"]
    e, d = rows["engineering"], rows["data"]
    assert (e["bots"], d["bots"]) == (2, 2)
    assert e["presence"]["counts"]["working"] == 1
    assert e["presence"]["counts"]["down"] == 0          # data's dead pane
    assert d["presence"]["counts"]["idle"] == 1          # is not eng's
    assert d["presence"]["counts"]["down"] == 1
    assert e["presence"]["live_poll"] == "ok"
    assert (e["open"], e["attention"], e["overdue"]) == (1, 1, 1)
    assert (d["open"], d["attention"], d["overdue"]) == (1, 0, 0)
    assert e["orphaned"] is None
    assert "no bot directories" in e["orphaned_reason"]
    assert d["newest_report_at"] and d["reports_24h"] == 1
    assert e["newest_report_at"] is None and e["reports_24h"] == 0
    assert e["capture"] == "full" and e["last_activity_at"]
    assert ov["data"]["capture_config"] == "ok"
    h = ov["data"]["host"]
    assert h["daemon_serving"] is False
    assert (h["spool_files"], h["spool_state"]) == (0, "ok")
    assert isinstance(h["ingest_lag_s"], float)
    assert h["rows"] is None and h["rows_reason"] == "not_counted"
    assert h["version"] == "b" * 40
    # Exact counts remain available when the operator requests diagnostics.
    summary = client.get("/api/summary?counts=true").json()
    assert summary["state"] == "ok" and summary["data"]["counts"]["ingest_ledger"] > 0
    assert summary["data"]["counts_state"] == "counted"
    assert any("COUNT(" in query.upper() and "INGEST_LEDGER" in query.upper()
               for query in queries)
    assert h["last_ingest_at"] == ov["provenance"]["last_ingest_at"]

    # the orphan split once the bots' directories exist: engineering's
    # id'd overdue dispatch predates its bot's `.spawn` (a restart since)
    # -> orphaned; data has no `.spawn` -> the matcher's "not an orphan"
    for fleet in ("engineering", "data"):
        bd = tmp_path / "local" / fleet / "runtime" / "bots" / "one"
        bd.mkdir(parents=True)
        (bd / "bot.conf").write_text('export BOT_ID="one"\n')
    (tmp_path / "local" / "engineering" / "runtime" / "bots" / "one"
     / "data").mkdir()
    spawn = (tmp_path / "local" / "engineering" / "runtime" / "bots" / "one"
             / "data" / ".spawn")
    spawn.write_text("")
    import os
    import time
    later = time.time() + 5          # the restart landed AFTER the dispatch
    os.utime(spawn, (later, later))
    rows = {r["alias"]: r
            for r in client.get("/api/overview").json()["data"]["fleets"]}
    assert (rows["engineering"]["orphaned"],
            rows["engineering"]["orphaned_reason"]) == (1, None)
    assert (rows["data"]["orphaned"], rows["data"]["orphaned_reason"]) == (0, None)

    # nobody can open that bot's folder: unknown for its fleet, not zero and not "no bot
    # directories"; the other fleet still counts
    two = tmp_path / "local/engineering/runtime/bots/two"
    two.mkdir()
    (two / "bot.conf").write_text('export BOT_ID="two"\n')
    shut = {"engineering/runtime/bots/one"}
    real = Path.stat

    def answer(path, **options):  # as the system answers for a folder of mode 000, whoever runs the test
        if path.name in ("bot.conf", ".spawn") and str(path.parent.relative_to(tmp_path / "local")) in shut:
            raise PermissionError(13, "Permission denied")
        return real(path, **options)
    monkeypatch.setattr(Path, "stat", answer)
    rows = {r["alias"]: r
            for r in client.get("/api/overview").json()["data"]["fleets"]}
    assert rows["engineering"]["orphaned"] is None
    assert "one's folder can't be opened" in rows["engineering"]["orphaned_reason"]
    assert (rows["data"]["orphaned"], rows["data"]["orphaned_reason"]) == (0, None)
    # only its data folder is shut
    shut = {"engineering/runtime/bots/one/data"}
    rows = {r["alias"]: r
            for r in client.get("/api/overview").json()["data"]["fleets"]}
    assert rows["engineering"]["orphaned"] is None
    assert "one's folder can't be opened" in rows["engineering"]["orphaned_reason"]
    shut = {"engineering/runtime/bots/one", "engineering/runtime/bots/two"}
    rows = {r["alias"]: r
            for r in client.get("/api/overview").json()["data"]["fleets"]}
    assert rows["engineering"]["orphaned"] is None
    assert "none of this fleet's bot folders" in rows["engineering"]["orphaned_reason"]


@pytest.mark.parametrize("case, sent, due, count", [
    ("lost", 3, 2, 1),
    ("lost, its deadline written in another zone", 3, 2, 1),
    ("not due, its deadline written in another zone", 3, -2, 0),
    ("past the cap", 25, 24, 0),
    ("past the default cap, which is off", 25, 24, 1),
    ("past a smaller cap", 3, 2, 0),
    ("its bot reported lately", 3, 2, 0),
    ("its bot reported an hour ago", 3, 2, 1),
    ("its deadline was moved ahead", 3, 2, 0),
    ("its moved deadline has passed", 30, 28, 1),
    ("no deadline", 3, None, 0),
    ("assigned as a task", 3, 2, 0),
])
def test_the_overview_counts_the_orphans_that_the_watchdog_counts(tmp_path, monkeypatch, case, sent, due, count):
    now = datetime.now(timezone.utc)

    def ago(hours, zone=timezone.utc):
        return (now - timedelta(hours=hours)).astimezone(zone).isoformat()

    monkeypatch.delenv("DISPATCH_PROGRESS_GRACE_S", raising=False)
    monkeypatch.setenv("DISPATCH_OVERDUE_MAX_AGE_S",
                       {"past the default cap, which is off": "0", "past a smaller cap": "3600"}.get(case, "86400"))
    # a time east of UTC reads as later text than the same moment in UTC, a time west of it as earlier
    zone = timezone(timedelta(hours=9 if due == 2 else -9)) if "another zone" in case else timezone.utc
    task, assignment = "wi_" + "a" * 32, "asg_" + "a" * 32
    worker, manager = "bot:engineering/one", "bot:engineering/mgr"
    fact = {"emitter": "t", "fleet": "engineering"}
    batch = [
        {**fact, "event_type": "work_item", "occurred_at": ago(sent), "payload": {
            "work_item_id": task, "title": "work", "created_by": manager, "workstream_id": "ws-test"}},
        {**fact, "event_type": "assignment", "occurred_at": ago(sent), "payload": {
            "assignment_id": assignment, "work_item_id": task, "assignee": worker, "assigned_by": manager,
            **({} if due is None else {"expected_by": ago(due, zone)})},
         **({} if case == "assigned as a task" else {"source_ref": "dispatch-log:t-1-aaaa"})}]
    if "reported" in case:
        batch.append({**fact, "event_type": "task", "occurred_at": ago(0.1 if "lately" in case else 1), "payload": {
            "work_item_id": task, "assignment_id": assignment, "event": "progress", "actor": worker}})
    if "moved" in case:
        batch.append({**fact, "event_type": "task", "occurred_at": ago(2), "payload": {
            "work_item_id": task, "assignment_id": assignment, "event": "deadline_changed", "actor": manager,
            "by": manager, "reason": "More time", "deadline": ago(-5 if "ahead" in case else 1)}})
    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    emit_batch(tmp_path, batch, require_commit=True)
    bots = tmp_path / "local/engineering/runtime/bots"
    (bots / "one/data").mkdir(parents=True)
    (bots / "one/bot.conf").write_text('export BOT_ID="one"\n')
    (bots / "one/data/.spawn").write_text("")
    started = now.timestamp() - (sent - 0.5) * 3600
    os.utime(bots / "one/data/.spawn", (started, started))
    package = source_package()

    answer = TestClient(create_app(tmp_path, sampler=_TwinSampler(), package=package)).get("/api/overview").json()

    row = next(row for row in answer["data"]["fleets"] if row["alias"] == "engineering")
    assert (row["open"], row["orphaned"], row["orphaned_reason"]) == (1, count, None)
    watchdog = load_lib_module(package.native, "dispatch-overdue.py")
    found = watchdog.orphaned_all(int(now.timestamp()), watchdog._resolve_max_age(), str(bots),
                                  fleet="engineering", root=str(tmp_path))
    assert sum(map(len, found.values())) == count


def test_overview_discloses_a_missing_live_poll_and_a_malformed_policy(tmp_path):
    """The strip never fakes the half it lacks: with no sampler the
    verdicts come from the record alone and `live_poll` says so; a
    malformed capture.json is disclosed, the modes shown being defaults."""
    _seed_twins_with_deadlines(tmp_path)

    class _NoSampler(_TwinSampler):
        available = False

    client = TestClient(create_app(tmp_path, sampler=_NoSampler(), package=source_package()))
    rows = {r["alias"]: r
            for r in client.get("/api/overview").json()["data"]["fleets"]}
    assert rows["engineering"]["presence"]["live_poll"] == "unavailable"
    assert rows["engineering"]["presence"]["counts"]["working"] == 1
    assert rows["data"]["presence"]["counts"]["down"] == 0   # no live poll
    (tmp_path / "state" / "plane" / "capture.json").write_text("{nope")
    ov = client.get("/api/overview").json()["data"]
    assert ov["capture_config"] == "malformed"
    # The shipped default since 2026-09-20 is `full`, and this line asserts the
    # DISPLAY falls back to it while `capture_config: malformed` discloses that
    # the shown modes are defaults, not policy. (The recorder itself writes
    # nothing at all under a malformed file — CaptureConfigError — so no body is
    # stored on the strength of this display.)
    assert {r["capture"] for r in ov["fleets"]} == {"full"}
    assert ov["host"]["version"] is None, "this copy has no commit to name"
    assert ov["host"]["claude"] is None, "nobody told this app how Claude is signed in"


# --- chunk L (#1479): what the operator reads ---------------------------------

_UNSET = object()          # `title=None` MEANS wordless — hence a sentinel


def _dispatch(root: Path, h: str, *, expected_by: str | None,
              tx_state: str | None, fleet: str = "f",
              worker: str | None = None, mgr: str | None = None,
              at: str | None = None, title=_UNSET) -> str:
    """One dispatched assignment: work item + assignment + task_request, and
    optionally one transmission row in *tx_state* (None = no transmission).
    Returns the assignment id.

    `title=None` emits an orphan assignment without a work item; the task
    reducer exposes that as an issue, not a Task card. `at` stamps the dispatch
    instant (default: whatever ingest stamps).

    *h* seeds every id, so ids stay distinct per row; `(h * 32)[:32]` keeps
    a one-character *h* reading `asg_1111…` as it always did and lets a
    longer tag repeat to the same width."""
    stem = (h * 32)[:32]
    mgr = mgr or f"bot:{fleet}/erlich"
    worker = worker or f"bot:{fleet}/ramanujan"
    if title is _UNSET:
        title = f"task {h}"
    asg = {"assignment_id": "asg_" + stem, "work_item_id": "wi_" + stem,
           "assignee": worker, "assigned_by": mgr,
           "dispatch_msg_id": "msg_" + stem}
    if expected_by:
        asg["expected_by"] = expected_by
    assignment = {"event_type": "assignment", "emitter": "t", "fleet": fleet,
                  "payload": asg}
    if at:
        assignment["occurred_at"] = at
    initialize_plane(root)
    emit_batch(root, ([] if title is None else [
        {"event_type": "work_item", "emitter": "t", "fleet": fleet,
         "payload": {"work_item_id": "wi_" + stem, "title": title,
                     "created_by": mgr, "workstream_id": "ws-test"}}]) + [
        assignment,
        {"event_type": "communication", "emitter": "t", "fleet": fleet,
         "payload": {"msg_id": "msg_" + stem, "sender": mgr,
                     "recipient": worker, "message_class": "task_request",
                     "command_type": "task", "body": title or f"go {h}"}}])
    if tx_state:
        emit_batch(root, [{
            "event_type": "transmission", "emitter": "t", "fleet": fleet,
            "payload": {"msg_id": "msg_" + stem, "attempt_no": 1,
                        "carrier": "tmux",
                        "destination": worker.rsplit("/", 1)[-1],
                        "state": tx_state}}])
    return "asg_" + stem


def test_tasks_payload_stamps_the_terminal_instant_and_the_attention_reason(tmp_path):
    """A finished task carries the reducer's first terminal event so its card
    reads "completed 1m ago" instead of a deadline it no longer has; an attention
    row carries WHY (`attention_reason`: never_activated / overdue, primary
    first) and since when; an open, delivered, not-yet-due row carries
    neither."""
    _seed_conversation(tmp_path)                                    # asg_{H}: completed
    _dispatch(tmp_path, "1", expected_by="2020-01-01T00:00:00+00:00",
              tx_state="carrier_queued")                            # queued, never activated, overdue
    _dispatch(tmp_path, "2", expected_by="2099-01-01T00:00:00+00:00",
              tx_state="pane_submitted")                            # delivered, not due
    _dispatch(tmp_path, "3", expected_by="2020-01-01T00:00:00+00:00",
              tx_state="pane_submitted")                            # delivered, overdue
    rows = _tasks(tmp_path)
    done = rows[f"asg_{H}"]
    assert done["state"] == "completed" and done["terminal_event"]["occurred_at"]
    assert done["current_assignment"] is None
    assert done["attention"] is False and done["attention_reason"] == []
    assert done["attention_since"] is None
    queued = rows["asg_" + "1" * 32]
    assert queued["attention"] is True and queued["terminal_event"] is None
    assert queued["attention_reason"] == ["never_activated", "overdue"]
    assert queued["attention_since"] == queued["current_assignment"]["occurred_at"]
    fine = rows["asg_" + "2" * 32]
    assert fine["attention"] is False and fine["attention_reason"] == []
    assert fine["terminal_event"] is None
    assert fine["current_assignment"]["expected_by"].startswith("2099")
    late = rows["asg_" + "3" * 32]
    assert late["attention"] is True and late["attention_reason"] == ["overdue"]
    assert late["attention_since"] == late["current_assignment"]["expected_by"]


# --- chunk L, the fold: one row, the queue's own arms, totals with caveats --

def _tasks(root: Path) -> dict:
    return {assignment["assignment_id"]: task
            for task in TestClient(create_app(root, package=source_package()))
            .get("/api/tasks").json()["data"]["tasks"]
            for assignment in task["assignment_history"]}


def test_status_and_its_instant_come_from_the_same_terminal_row(tmp_path):
    """Fold F1 (#1479): an assignment with TWO terminal events must not show
    one event's name over the other's instant. `completed` is ingested FIRST
    and stamped LATER; `superseded` lands after it carrying an EARLIER
    occurred_at. Ledger order is authoritative (queries.py:5-8), so the status
    is `completed` and the instant is completed's — the first build read the
    instant from a separate MIN(occurred_at) and printed superseded's."""
    _dispatch(tmp_path, "4", expected_by=None, tx_state="pane_submitted")
    aid, wid = "asg_" + "4" * 32, "wi_" + "4" * 32
    later, earlier = "2026-01-02T00:00:00+00:00", "2026-01-01T00:00:00+00:00"
    for event, ts in (("completed", later), ("superseded", earlier)):
        emit_batch(tmp_path, [{
            "event_type": "task", "emitter": "t", "fleet": "f",
            "occurred_at": ts,
            "payload": {"event": event, "work_item_id": wid,
                        "assignment_id": aid}}])
    row = _tasks(tmp_path)[aid]
    assert row["state"] == "completed"
    assert row["terminal_event"]["occurred_at"] == later


def test_every_attention_arm_is_stamped_by_the_query_that_selected_it(tmp_path):
    """Fold F2 (#1479): the reason a card is in the queue comes from
    ATTENTION_ARMS_SQL — the query that selected it — one column per arm,
    never a second derivation beside it. A failed send, a queued-and-never-
    delivered send and a passed deadline are three different remedies; both
    send arms date from the dispatch, a bare deadline from the deadline."""
    _dispatch(tmp_path, "5", expected_by=FUTURE, tx_state="failed")
    _dispatch(tmp_path, "6", expected_by=FUTURE, tx_state="carrier_queued")
    _dispatch(tmp_path, "7", expected_by=PAST, tx_state=None)
    _dispatch(tmp_path, "8", expected_by=PAST, tx_state="failed")
    rows = _tasks(tmp_path)
    failed = rows["asg_" + "5" * 32]
    assert failed["attention_reason"] == ["send_failed"]
    assert failed["attention_since"] == failed["current_assignment"]["occurred_at"]
    queued = rows["asg_" + "6" * 32]
    assert queued["attention_reason"] == ["never_activated"]
    assert queued["attention_since"] == queued["current_assignment"]["occurred_at"]
    late = rows["asg_" + "7" * 32]
    assert late["attention_reason"] == ["overdue"]     # no transmission = silence
    assert late["attention_since"] == late["current_assignment"]["expected_by"]
    both = rows["asg_" + "8" * 32]
    assert both["attention_reason"] == ["send_failed", "overdue"]
    assert both["attention_since"] == both["current_assignment"]["occurred_at"]
    # the arms EXHAUST attention, which is what makes the card's bare
    # "needs you" fallback unreachable
    assert all(r["attention_reason"] for r in rows.values() if r["attention"])
    assert not any(r["attention_reason"] for r in rows.values()
                   if not r["attention"])


def _canonical_delivery(root: Path, h: str, *, tx_state: str | None,
                        fleet: str = "f", recipient: str | None = None) -> str:
    """The `assignment deliver` shape: the assignment row carries NO
    dispatch_msg_id; the task communication links task + assignment."""
    stem = (h * 32)[:32]
    mgr, worker = f"bot:{fleet}/erlich", f"bot:{fleet}/ramanujan"
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "t", "fleet": fleet,
         "payload": {"work_item_id": "wi_" + stem, "title": f"task {h}",
                     "created_by": mgr, "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": "t", "fleet": fleet,
         "payload": {"assignment_id": "asg_" + stem, "work_item_id": "wi_" + stem,
                     "assignee": worker, "assigned_by": mgr,
                     "expected_by": FUTURE}},
        {"event_type": "communication", "emitter": "t", "fleet": fleet,
         "payload": {"msg_id": "msg_" + stem, "sender": mgr,
                     "recipient": recipient or worker, "message_class": "task_request",
                     "command_type": "task", "work_item_id": "wi_" + stem,
                     "assignment_id": "asg_" + stem, "body": f"go {h}"}}])
    if tx_state:
        emit_batch(root, [{
            "event_type": "transmission", "emitter": "t", "fleet": fleet,
            "payload": {"msg_id": "msg_" + stem, "attempt_no": 1, "carrier": "tmux",
                        "destination": "ramanujan", "state": tx_state}}])
    return "asg_" + stem


@pytest.mark.parametrize("receipt", ["delivered", "altered", None])
@pytest.mark.parametrize("before", [(), ("failed",)], ids=["first try", "after a failed one"])
def test_a_receipt_tells_where_nobody_saw_the_message_go_in(tmp_path, before, receipt):
    """An attempt nobody could follow to its end is recorded as unknown. Once the bot's receipt reads delivered, the board
    treats the assignment as after a submitted send: nothing at first, and later that the bot is quiet. Without such a
    receipt it stays what it was."""
    from datetime import datetime, timedelta, timezone

    wire = "sha256:" + "a" * 64
    old = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat()
    for tag, at in (("d1", None), ("d2", old)):
        _dispatch(tmp_path, tag, expected_by=FUTURE, tx_state=None, at=at)
        facts = [("failed", {})] * len(before) + [("unknown", {"wire_sha256": wire, "wire_bytes": 9})]
        if receipt:
            facts.append(("received", {"received_bytes": 9, "received_sha256":
                                       wire if receipt == "delivered" else "sha256:" + "b" * 64}))
        emit_batch(tmp_path, [{"event_type": "transmission", "emitter": "t", "fleet": "f", "payload": {
            "msg_id": "msg_" + tag * 16, "attempt_no": number, "carrier": "tmux", "destination": "ramanujan",
            "state": state, **proof}} for number, (state, proof) in enumerate(facts, 1)])
    rows = _tasks(tmp_path)
    trouble = ["send_failed"] if before else ["never_activated"]
    arrived = receipt == "delivered"
    assert rows["asg_" + "d1" * 16]["attention_reason"] == ([] if arrived else trouble)
    assert rows["asg_" + "d2" * 16]["attention_reason"] == (["stale_task"] if arrived else trouble)
    threads = TestClient(create_app(tmp_path, package=source_package())).get("/api/channel").json()["data"]["threads"]
    assert [thread["delivered"] for thread in threads] == [arrived] * 2


def test_board_joins_canonical_task_delivery_not_only_dispatch_msg_id(tmp_path):
    """S5a-05: canonical delivery never writes assignments.dispatch_msg_id, so
    its failed send must still raise send_failed and fill the delivery field;
    a queued one stays never_activated and a submitted one stays quiet. A task
    communication addressed to someone else is not this assignment's delivery."""
    failed = _canonical_delivery(tmp_path, "c1", tx_state="failed")
    queued = _canonical_delivery(tmp_path, "c2", tx_state="carrier_queued")
    fine = _canonical_delivery(tmp_path, "c3", tx_state="pane_submitted")
    stray = _canonical_delivery(tmp_path, "c4", tx_state="failed",
                                recipient="bot:f/someone-else")
    rows = _tasks(tmp_path)
    assert rows[failed]["attention_reason"] == ["send_failed"]
    assert rows[failed]["delivery"]["message_id"] == "msg_" + ("c1" * 16)
    assert rows[failed]["current_assignment"]["dispatch_message_id"] == "msg_" + ("c1" * 16)
    assert rows[queued]["attention_reason"] == ["never_activated"]
    assert rows[fine]["attention"] is False
    assert rows[fine]["delivery"]["integrity"] == "unconfirmed"
    assert rows[stray]["attention"] is False and rows[stray]["delivery"] is None
    # How far the instructions got (#3578), on the card and on the task's own page. Without a delivery an older
    # producer's assignment can't tell.
    assert {name: rows[name]["current_assignment"]["instructions_state"] for name in (failed, queued, fine, stray)} == {
        failed: "not_in", queued: "typed", fine: "typed", stray: None}
    client = TestClient(create_app(tmp_path, package=source_package()))
    page = client.get("/api/tasks/wi_" + "c1" * 16 + "?fleet=f").json()["data"]["task"]
    assert page["delivery"] == {"message_id": "msg_" + "c1" * 16, "integrity": None}
    assert page["current_assignment"]["instructions_state"] == "not_in"


def test_overview_attention_is_the_boards_owning_fleet_count(tmp_path):
    """S5a-06: the strip and the board count the same cards. Work fleet `a`
    owns but assigned a bot of fleet `b` is `a`'s attention on both surfaces;
    the assignee axis stays `open`, disclosed as such."""
    _dispatch(tmp_path, "a1", fleet="a", worker="bot:b/ramanujan",
              expected_by=PAST, tx_state=None)
    _dispatch(tmp_path, "b1", fleet="b", expected_by=FUTURE, tx_state="pane_submitted")
    client = TestClient(create_app(tmp_path, package=source_package()))
    fleets = {r["alias"]: r for r in client.get("/api/overview").json()["data"]["fleets"]}
    for alias in ("a", "b"):
        board = client.get(f"/api/tasks?fleet={alias}").json()["data"]
        assert fleets[alias]["attention"] == board["attention_count"]
        assert fleets[alias]["attention_scope"] == "owning_fleet_tasks"
    assert (fleets["a"]["attention"], fleets["b"]["attention"]) == (1, 0)
    assert fleets["b"]["open_scope"] == "assigned_to_fleet_bots"



def test_overview_summary_skips_board_presentation_and_delivery_evidence(tmp_path, monkeypatch):
    from claudlobby.plane import view

    _canonical_delivery(tmp_path, "d1", tx_state="failed", fleet="a")
    _dispatch(tmp_path, "d2", fleet="a", worker="bot:b/ramanujan",
              expected_by=PAST, tx_state=None)
    _canonical_delivery(tmp_path, "d3", tx_state="pane_submitted", fleet="b")
    client = TestClient(create_app(tmp_path, package=source_package()))
    boards = {alias: client.get(f"/api/tasks?fleet={alias}").json()["data"]
              for alias in ("a", "b")}
    # The shared reducer still supplies failed-delivery/deadline attention;
    # only the board's presentation and extra evidence reads are unnecessary.
    def no_cards(*args, **kwargs):
        pytest.fail("overview constructed board presentation")
    for name in ("_fetch_tasks", "_task_assignment", "_task_event", "read_instructions"):
        monkeypatch.setattr(view, name, no_cards)
    for name in ("NUDGE_STATE_SQL", "DELIVERY_STATUS_SQL"):
        monkeypatch.setattr(view, name, "INVALID presentation-only SQL")
    body = client.get("/api/overview").json()
    assert body["state"] == "ok"
    fleets = {row["alias"]: row for row in body["data"]["fleets"]}
    for alias, board in boards.items():
        assert fleets[alias]["attention"] == board["attention_count"]
        assert fleets[alias]["overdue"] == sum(
            "overdue" in card["attention_reason"] for card in board["tasks"])
        assert fleets[alias]["attention_truncated"] == board["truncated"]
    assert (fleets["a"]["attention"], fleets["a"]["overdue"]) == (2, 1)
    assert fleets["b"]["attention"] == 0


def _add_unrelated_summary_constructs(root, count, *, fleet_uid=None):
    """Only synthetic constructs in this test's private database."""
    import sqlite3
    conn = sqlite3.connect(root / "state" / "plane" / "plane.db")
    conn.executemany(
        "INSERT INTO work_items (ingest_seq,event_id,schema_version,occurred_at,"
        "ingested_at,host_uid,fleet_uid,emitter,work_item_id,title,created_by_uid) "
        "SELECT ?,?,'1',occurred_at,ingested_at,host_uid,?,'claudlobby.tasks.v999',?,'synthetic',"
        "created_by_uid FROM work_items LIMIT 1",
        [(1000000 + n, f"ev_{n:032x}", fleet_uid or "fleet_" + "f" * 32,
          f"wi_{n:032x}") for n in range(count)])
    conn.commit()
    conn.close()


def test_overview_aggregate_task_selection_work_is_shared(tmp_path):
    from claudlobby.plane import view
    for n in range(8):
        _dispatch(tmp_path, f"{n + 1:x}a", fleet=f"team{n}",
                  expected_by=FUTURE, tx_state="pane_submitted")
    _dispatch(tmp_path, "e1", fleet="empty", expected_by=FUTURE,
              tx_state=None, title=None)
    def measure():
        conn = view._ro_conn(tmp_path / "state" / "plane" / "plane.db")
        ticks = 0
        def progress():
            nonlocal ticks
            ticks += 1
            return 0
        conn.set_progress_handler(progress, 1000)
        try:
            conn.execute("BEGIN")
            rows = view._fetch_overview(conn, view.Paths(tmp_path, package=source_package()),
                                        [], "unavailable")["fleets"]
            conn.set_progress_handler(None, 0)
            for row in rows:
                board = view._fetch_tasks(conn, row["alias"], root=tmp_path)
                assert row["attention"] == board["attention_count"]
                assert row["overdue"] == sum("overdue" in t["attention_reason"]
                                              for t in board["tasks"])
                assert row["attention_truncated"] == board["truncated"]
                if row["alias"] == "empty":
                    assert board["tasks"] == [] and board["issue_count"] > 0
                    assert board["issue_scope"] == "fleet"
        finally:
            conn.close()
        return ticks
    before = measure()
    _add_unrelated_summary_constructs(tmp_path, 12000)
    after = measure()
    print(f"aggregate overview SQLite callbacks/1000: {before} -> {after}")
    # One shared traversal and the deliberately retained empty-fleet audit
    # fit this generous allowance; nine repeated candidate scans do not.
    assert after - before < 150


def test_local_overview_candidate_page_and_reducer_share_snapshot(tmp_path, monkeypatch):
    """A committed competing prune must not split selection from reduction."""
    import sqlite3
    from claudlobby.plane import view

    _dispatch(tmp_path, "a1", fleet="owned", expected_by=PAST, tx_state=None)
    _dispatch(tmp_path, "b1", fleet="other", expected_by=FUTURE, tx_state=None)
    db = tmp_path / "state" / "plane" / "plane.db"
    task_id = "wi_" + "a1" * 16
    with sqlite3.connect(db) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        uid = writer.execute("SELECT fleet_uid FROM work_items WHERE work_item_id=?",
                             (task_id,)).fetchone()[0]
    original_pages, original_read = view.task_board_candidate_pages, view.read_tasks
    retained = []
    writes = []
    def concurrent_prune(conn, *, fleet_uids):
        pages = original_pages(conn, fleet_uids=fleet_uids)
        assert task_id in {tid for tid, _uid in pages[uid][0]}
        with sqlite3.connect(db) as writer:
            writes.append(writer.execute("DELETE FROM work_items WHERE work_item_id=?",
                                         (task_id,)).rowcount)
        return pages
    def observed_read(conn, *, fleet_uid, task_ids=None):
        snapshot = original_read(conn, fleet_uid=fleet_uid, task_ids=task_ids)
        if fleet_uid == uid:
            retained.append(any(task.task_id == task_id for task in snapshot.tasks))
        return snapshot
    monkeypatch.setattr(view, "task_board_candidate_pages", concurrent_prune)
    monkeypatch.setattr(view, "read_tasks", observed_read)
    # No owner admission callback: this is the ordinary localhost route.
    result = TestClient(create_app(tmp_path, package=source_package())).get("/api/overview").json()
    assert result["state"] == "ok"
    assert writes == [1]  # The competing writer actually committed.
    assert retained == [True]
    with sqlite3.connect(db) as reader:
        assert reader.execute("SELECT 1 FROM work_items WHERE work_item_id=?",
                              (task_id,)).fetchone() is None


def test_overview_batched_task_pages_preserve_reducer_and_board_pagination(tmp_path, monkeypatch):
    from claudlobby.plane import view
    _seed_conversation(tmp_path)  # completed task, linked report history
    _dispatch(tmp_path, "a1", fleet="many", expected_by=PAST, tx_state=None)
    _dispatch(tmp_path, "e1", fleet="empty", expected_by=FUTURE,
              tx_state=None, title=None)
    conn = view._ro_conn(tmp_path / "state" / "plane" / "plane.db")
    uid = conn.execute("SELECT uid FROM identity_registry WHERE kind='fleet' AND alias='many'").fetchone()[0]
    conn.close()
    _add_unrelated_summary_constructs(tmp_path, 205, fleet_uid=uid)
    original_read = view.read_tasks
    empty_audits = []
    def audited(conn, *, fleet_uid, task_ids=None):
        if task_ids is None:
            empty_audits.append(fleet_uid)
        return original_read(conn, fleet_uid=fleet_uid, task_ids=task_ids)
    monkeypatch.setattr(view, "read_tasks", audited)
    client = TestClient(create_app(tmp_path, package=source_package()))
    overview = client.get("/api/overview").json()
    assert overview["state"] == "ok"
    for row in overview["data"]["fleets"]:
        board = client.get(f"/api/tasks?fleet={row['alias']}").json()["data"]
        assert row["attention"] == board["attention_count"]
        assert row["overdue"] == sum("overdue" in t["attention_reason"] for t in board["tasks"])
        assert row["attention_truncated"] == board["truncated"]
        if row["alias"] == "empty":
            assert row["uid"] in empty_audits
            assert board["issue_count"] > 0 and board["issue_scope"] == "fleet"
        if row["alias"] == "many":
            assert len(board["tasks"]) == 200 and board["truncated"]
            assert all(not task["resolved"] for task in board["tasks"])
            cursor = board["task_page"]["next_cursor"]
            older = client.get("/api/tasks", params={"fleet": "many", "cursor": cursor}).json()["data"]
            assert len(older["tasks"]) == 6 and not older["truncated"]
            assert not {t["task_id"] for t in board["tasks"]} & {t["task_id"] for t in older["tasks"]}


def test_host_samples_seek_latest_values_without_sorting_metric_history(tmp_path):
    import sqlite3
    from claudlobby.plane import view

    initialize_plane(tmp_path)
    _full_capture(tmp_path)
    db = tmp_path / "state" / "plane" / "plane.db"
    empty = view._ro_conn(db)
    try:
        assert view._host_samples(empty) is None
    finally:
        empty.close()
    emit_batch(tmp_path, [{"event_type": "metric_sample", "emitter": "probe",
        "payload": {"subject_kind": "host", "subject": host,
                    "metric": "host.load", "value": value}}
        for host, value in (("first", 1), ("second", 2))])
    db = tmp_path / "state" / "plane" / "plane.db"
    conn = sqlite3.connect(db)
    host, subject = conn.execute(
        "SELECT host_uid, subject_uid FROM metric_samples ORDER BY ingest_seq LIMIT 1"
    ).fetchone()
    conn.executemany(
        "INSERT INTO metric_samples (ingest_seq,event_id,schema_version,"
        "occurred_at,ingested_at,host_uid,emitter,subject_kind,subject_uid,metric,value) "
        "VALUES (?,?,'1','2020-01-01','2026-01-01',?,'probe','host',?,'host.load',?)",
        [(1_000_000 + n, f"sample_{n}", host, subject,
          "null" if n == 19_999 else "3") for n in range(20_000)])
    # Retained samples still count after their subject leaves the registry.
    conn.execute("DELETE FROM identity_registry WHERE uid=?", (subject,))
    conn.commit()
    conn.close()
    conn = view._ro_conn(db)
    steps = 0
    def bounded_work():
        nonlocal steps
        steps += 1
        # Index seeks stay below 10,000 VM steps; DISTINCT walks this history.
        return int(steps > 10)
    conn.set_progress_handler(bounded_work, 1000)
    try:
        samples = view._host_samples(conn)
    finally:
        conn.close()
    # Newest ingest wins across hosts, even with an older producer timestamp;
    # a recorded JSON null stays unknown, never replaced by an older value.
    assert samples == {"host.load": {"value": None, "occurred_at": "2020-01-01"}}


@pytest.mark.parametrize("history", ["other-fleet-requests", "own-fleet-system"])
def test_task_permission_probe_does_not_scan_other_fleet_history(tmp_path, history):
    """Unrelated system history must not exhaust a small board's read budget.

    Count SQLite VM work instead of wall time: the old unscoped permission
    prefilter walked every system row before examining one selected task.
    """
    import sqlite3
    from claudlobby.plane import view
    from claudlobby.task_permissions import EMITTER

    _dispatch(tmp_path, "a1", fleet="owned", expected_by=FUTURE,
              tx_state="pane_submitted")
    db = tmp_path / "state" / "plane" / "plane.db"
    conn = sqlite3.connect(db)
    host, fleet, task_id = conn.execute(
        "SELECT host_uid, fleet_uid, work_item_id FROM work_items LIMIT 1").fetchone()
    # Direct writers stay inside this pytest-owned database. Neither another
    # fleet's requests nor unrelated own-fleet events confer task authority.
    conn.executemany(
        "INSERT INTO events (ingest_seq,event_id,schema_version,occurred_at,"
        "ingested_at,host_uid,fleet_uid,emitter,kind,event,detail) "
        "VALUES (?,?,?,'2026-01-01','2026-01-01',?,?,?,'system',?,?)",
        [(1_000_000 + n, f"ev_{n:032x}", "1", host,
          fleet if history == "own-fleet-system" else "fleet_" + "f" * 32,
          EMITTER, "heartbeat" if history == "own-fleet-system" else "permission_requested",
          json.dumps({"task_id": task_id})) for n in range(12_000)])
    conn.commit()
    conn.close()

    conn = view._ro_conn(db)
    steps = 0
    # One tick per 1,000 VM steps. The board reads in under 1,000 on the
    # permission index; the fleet-system index walks the 12,000 own-fleet
    # rows in about 85,000, so 10,000 tells the two apart (#2525).
    def bounded_work():
        nonlocal steps
        steps += 1
        return int(steps > 10)
    conn.set_progress_handler(bounded_work, 1000)
    try:
        board = view._fetch_tasks(conn, "owned", root=tmp_path)
    finally:
        conn.close()
    assert len(board["tasks"]) == 1
    assert board["attention_count"] == 0
    assert board["tasks"][0]["task_id"] == task_id


def test_the_arms_query_selects_exactly_the_attention_query(tmp_path):
    """Both are built from `queries.ATTENTION_ARMS`, so the queue and the
    reasons cannot disagree about who is in it — a new arm reaches both or
    neither."""
    import sqlite3 as _sq

    from claudlobby.plane import view
    from claudlobby.plane.queries import (ATTENTION_ARMS_SQL, ATTENTION_SQL,
                                          attention_arms_params, attention_params)

    _seed_conversation(tmp_path)                       # a closed one
    _dispatch(tmp_path, "5", expected_by=FUTURE, tx_state="failed")
    _dispatch(tmp_path, "6", expected_by=FUTURE, tx_state="carrier_queued")
    _dispatch(tmp_path, "7", expected_by=PAST, tx_state=None)
    _dispatch(tmp_path, "9", expected_by=FUTURE, tx_state="pane_submitted")
    conn = _sq.connect(tmp_path / "state" / "plane" / "plane.db")
    now = view._now_iso()
    plain = {r[0] for r in conn.execute(ATTENTION_SQL, attention_params(now))}
    armed = {r[0] for r in conn.execute(ATTENTION_ARMS_SQL, attention_arms_params(now))}
    conn.close()
    assert plain == armed and len(plain) == 3


def test_the_header_totals_ship_with_their_disclosures(tmp_path):
    """Fold F5 (#1479): the totals are the SERVER's, summed once, and carry
    what the page dropped when it summed the cards itself — the unconfirmed
    share of the bot count and the worst live-poll state on the host."""
    _seed_twins_with_deadlines(tmp_path)
    client = TestClient(create_app(tmp_path, sampler=_TwinSampler(), package=source_package()))
    data = client.get("/api/overview").json()["data"]
    cards, t = data["fleets"], data["totals"]
    assert t["fleets"] == 2
    assert t["bots"] == sum(c["bots"] for c in cards) == 4
    assert t["provisional"] == sum(c["provisional"] for c in cards) > 0
    assert t["working"] == 1 and t["attention"] == 1 and t["overdue"] == 1
    assert t["live_poll"] == "ok"

    class _NoSampler(_TwinSampler):
        available = False

    degraded = TestClient(create_app(tmp_path, sampler=_NoSampler(), package=source_package())) \
        .get("/api/overview").json()["data"]["totals"]
    assert degraded["live_poll"] == "unavailable"   # never swallowed by a sum


def test_totals_of_a_plane_with_no_fleet_are_zero_fleets_not_four_zeros(tmp_path):
    """A host that has recorded nothing under a fleet says so — the header
    reads "no fleet recorded" rather than four confident zeros."""
    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    emit_batch(tmp_path, [{"event_type": "system", "emitter": "t",
                           "payload": {"event": "daemon_started"}}])
    body = TestClient(create_app(tmp_path, package=source_package())).get("/api/overview").json()
    assert body["state"] == "ok"
    assert body["data"]["fleets"] == [] and body["data"]["totals"]["fleets"] == 0


# --- one canonical Task card, with lifecycle separate from delivery --------

def test_board_keeps_queued_and_reassigned_work_under_its_owning_fleet(tmp_path):
    from claudlobby.task_state import TASK_EMITTER

    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    queued = "wi_" + "1" * 32
    moved = "wi_" + "2" * 32
    first, second = "asg_" + "1" * 32, "asg_" + "2" * 32
    emit_batch(tmp_path, [
        {"event_type": "work_item", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"work_item_id": queued, "title": "Unassigned intake",
                     "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
        {"event_type": "work_item", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"work_item_id": moved, "title": "Move this task",
                     "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"assignment_id": first, "work_item_id": moved,
                     "assignee": "bot:g/worker", "assigned_by": "bot:f/mgr"}},
        {"event_type": "task", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"work_item_id": queued, "event": "escalated",
                     "actor": "bot:f/mgr", "question": "Which priority?", "by": "mgr"}},
        {"event_type": "communication", "emitter": "t", "fleet": "g",
         "payload": {"msg_id": "msg_" + "9" * 32, "sender": "bot:g/worker",
                     "recipient": "bot:g/mgr", "message_class": "chat",
                     "body": "fleet g is recorded"}},
    ], require_commit=True)
    client = TestClient(create_app(tmp_path, package=source_package()))
    room = client.get("/api/tasks?fleet=f").json()["data"]
    assert {r["task_id"] for r in room["tasks"]} == {queued, moved}
    intake = next(r for r in room["tasks"] if r["task_id"] == queued)
    assert intake["state"] == "queued" and intake["current_assignment"] is None
    assert intake["attention"] is True and intake["attention_reason"] == ["escalated"]
    assert intake["attention_question"] == "Which priority?"
    routed = next(r for r in room["tasks"] if r["task_id"] == moved)
    assert routed["state"] == "assigned"
    assert routed["current_assignment"]["assignment_id"] == first
    assert routed["current_assignment"]["assignee_alias"] == "bot:g/worker"
    other = client.get("/api/tasks?fleet=g").json()
    assert other["state"] == "ok"
    assert moved not in {r["task_id"] for r in other["data"]["tasks"]}

    emit_batch(tmp_path, [
        {"event_type": "task", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"work_item_id": moved, "assignment_id": first,
                     "event": "returned_blocked", "actor": "bot:g/worker"}},
        {"event_type": "assignment", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"assignment_id": second, "work_item_id": moved,
                     "assignee": "bot:f/worker", "assigned_by": "bot:f/mgr"}},
    ], require_commit=True)
    card = next(r for r in client.get("/api/tasks?fleet=f").json()["data"]["tasks"]
                if r["task_id"] == moved)
    assert card["state"] == "assigned" and card["assignment_count"] == 2
    assert card["current_assignment"]["assignment_id"] == second
    assert [a["assignment_id"] for a in card["assignment_history"]] == [first, second]
    emit_batch(tmp_path, [{"event_type": "task", "emitter": TASK_EMITTER, "fleet": "f",
                          "payload": {"work_item_id": moved, "assignment_id": second,
                                      "event": "completed", "actor": "bot:f/worker"}}], require_commit=True)
    closed = next(r for r in client.get("/api/tasks?fleet=f").json()["data"]["tasks"]
                  if r["task_id"] == moved)
    assert closed["state"] == "completed" and closed["current_assignment"] is None
    assert closed["terminal_event"]["event"] == "completed"
    assert closed["attention"] is False and closed["assignment_count"] == 2

    # The capped latest slice cannot certify that older intake needs nothing.
    emit_batch(tmp_path, [
        {"event_type": "work_item", "emitter": TASK_EMITTER, "fleet": "f",
         "payload": {"work_item_id": f"wi_{i:032x}", "title": f"Later {i}",
                     "created_by": "bot:f/mgr", "workstream_id": "ws-test"}}
        for i in range(201)], require_commit=True)
    capped = client.get("/api/tasks?fleet=f").json()["data"]
    assert len(capped["tasks"]) == 200 and capped["truncated"] is True
    assert queued not in {card["task_id"] for card in capped["tasks"]}
    assert capped["attention_count"] == 0  # only the visible slice is counted
    team = next(row for row in client.get("/api/overview").json()["data"]["fleets"]
                if row["alias"] == "f")
    assert team["attention"] == 0 and team["overdue"] == 0
    assert team["attention_truncated"] is True


def test_board_discloses_unknown_task_history_without_an_all_clear(tmp_path):
    from claudlobby.task_state import TASK_EMITTER

    _full_capture(tmp_path)
    initialize_plane(tmp_path)
    task_id = "wi_" + "9" * 32
    ambiguous = "wi_" + "8" * 32
    emit_batch(tmp_path, [{"event_type": "work_item", "emitter": "claudlobby.tasks.v999",
                          "fleet": "f", "payload": {"work_item_id": task_id,
                                                     "title": "Unknown producer",
                                                     "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
                         {"event_type": "work_item", "emitter": TASK_EMITTER, "fleet": "f",
                          "payload": {"work_item_id": ambiguous, "title": "Ambiguous workers",
                                      "created_by": "bot:f/mgr", "workstream_id": "ws-test"}},
                         *({"event_type": "assignment", "emitter": TASK_EMITTER, "fleet": "f",
                            "payload": {"assignment_id": "asg_" + stem * 32,
                                        "work_item_id": ambiguous,
                                        "assignee": "bot:f/" + bot,
                                        "assigned_by": "bot:f/mgr"}}
                           for stem, bot in (("8", "one"), ("7", "two")))], require_commit=True)
    data = TestClient(create_app(tmp_path, package=source_package())).get("/api/tasks").json()["data"]
    cards = {card["task_id"]: card for card in data["tasks"]}
    assert cards[task_id]["state"] is None
    assert cards[task_id]["resolved"] is False and cards[task_id]["attention"] is True
    assert "unknown_task_producer" in {issue["code"] for issue in cards[task_id]["issues"]}
    assert cards[ambiguous]["state"] is None and cards[ambiguous]["current_assignment"] is None
    assert "multiple_current_assignments" in {issue["code"] for issue in cards[ambiguous]["issues"]}
    assert data["issue_count"] >= 2 and data["attention_count"] == 2


def test_a_rail_row_carries_the_fleet_the_server_says_it_belongs_to(tmp_path):
    """Fold F5: WHICH fleet a roster row belongs to is stamped by the API
    (`inventory.fleet_of`, the one Python spelling), never parsed by the
    page — which had a third spelling that split on the FIRST `/` where
    `fleet_of` takes the LAST. A fleet identity is its own fleet; a human
    belongs to none, being a participant of every room."""
    _seed_twins(tmp_path)
    rail = {r["alias"]: r for r in TestClient(create_app(tmp_path, package=source_package()))
            .get("/api/identities").json()["data"]["identities"]}
    assert rail["bot:data/one"]["fleet"] == "data"
    assert rail["bot:engineering/one"]["fleet"] == "engineering"
    assert rail["data"]["kind"] == "fleet" and rail["data"]["fleet"] == "data"
    assert rail["human:chris"]["fleet"] is None
    room = TestClient(create_app(tmp_path, package=source_package())) \
        .get("/api/identities?fleet=data").json()["data"]["identities"]
    assert {r["fleet"] for r in room} == {"data", None}   # the fleet + a human


# --- the task loop's human arms (chunk M-A, #1481) ---------------------------

def _task_event(root: Path, stem: str, event: str, *, at: str,
                fleet: str = "f", **detail):
    emit_batch(root, [{
        "event_type": "task", "emitter": "t", "fleet": fleet, "occurred_at": at,
        "payload": {"work_item_id": "wi_" + (stem * 32)[:32],
                    "assignment_id": "asg_" + (stem * 32)[:32],
                    "event": event, **detail}}])


def test_an_escalation_is_attention_with_its_question_and_its_own_instant(tmp_path):
    """#1481 M3: `escalated` is NON-terminal, so nothing in the open set or
    the status ladder distinguishes it — the arm is what makes it visible.
    The card dates it from the ESCALATION, never from the dispatch (an old
    row escalated a minute ago must not read "needs you 3d ago"), and carries
    the question and the person off the event's own detail."""
    _full_capture(tmp_path)          # the question is CONTENT, like every prose
    _dispatch(tmp_path, "a", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "a", "escalated", at="2026-01-01T00:00:00+00:00",
                question="ship it without the migration?", by="erlich")
    row = _tasks(tmp_path)["asg_" + ("a" * 32)]
    assert row["attention"] is True
    assert row["attention_reason"] == ["escalated"]
    assert row["attention_since"] == "2026-01-01T00:00:00+00:00"
    assert row["attention_question"] == "ship it without the migration?"
    assert row["attention_by"] == "erlich"
    assert row["state"] == "assigned"          # escalation is attention, not lifecycle


def test_a_later_act_clears_the_escalation_with_no_second_door(tmp_path):
    """The arm holds only while `escalated` is the assignment's NEWEST task
    event. A worker's progress, a manager's withdrawal, a re-dispatch — any
    of them ends it, which is why nothing has to remember to un-escalate."""
    _dispatch(tmp_path, "b", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "b", "escalated", at="2026-01-01T00:00:00+00:00",
                question="which repo?", by="erlich")
    assert _tasks(tmp_path)["asg_" + ("b" * 32)]["attention_reason"] == ["escalated"]
    _task_event(tmp_path, "b", "progress", at="2026-01-01T01:00:00+00:00")
    cleared = _tasks(tmp_path)["asg_" + ("b" * 32)]
    assert cleared["attention"] is False and cleared["attention_reason"] == []
    assert cleared["attention_question"] is None
    # ...and a withdrawal ends it terminally, so the row leaves the board's queue
    _task_event(tmp_path, "b", "escalated", at="2026-01-01T02:00:00+00:00",
                question="again?", by="erlich")
    assert _tasks(tmp_path)["asg_" + ("b" * 32)]["attention_reason"] == ["escalated"]
    _task_event(tmp_path, "b", "cancelled", at="2026-01-01T03:00:00+00:00",
                reason="overtaken by events", by="erlich")
    withdrawn = _tasks(tmp_path)["asg_" + ("b" * 32)]
    assert withdrawn["attention"] is False and withdrawn["state"] == "cancelled"


def test_a_nudge_is_quiet_inside_its_grace_and_attention_past_it(tmp_path):
    """#1481 M6: a nudge is an ASK and the manager is owed a moment, so it is
    not attention until `NUDGE_GRACE_S` has passed with no act. Both sides of
    the boundary, off ONE clock — the grace and the deadline arm derive from
    the same `now` through `attention_params`, so they can never disagree."""
    from datetime import datetime, timedelta, timezone

    from claudlobby.plane.queries import NUDGE_GRACE_S

    _full_capture(tmp_path)          # the nudge's reason is CONTENT, like the question
    now = datetime.now(timezone.utc)
    fresh = (now - timedelta(seconds=NUDGE_GRACE_S // 2)).isoformat()
    stale = (now - timedelta(seconds=NUDGE_GRACE_S * 2)).isoformat()
    _dispatch(tmp_path, "c", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "c", "nudged", at=fresh, reason="any movement?", by="chris")
    assert _tasks(tmp_path)["asg_" + ("c" * 32)]["attention"] is False

    _dispatch(tmp_path, "d", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "d", "nudged", at=stale, reason="any movement?", by="chris")
    row = _tasks(tmp_path)["asg_" + ("d" * 32)]
    assert row["attention_reason"] == ["nudged"]
    assert row["attention_since"] == stale
    assert row["attention_by"] == "chris"
    assert row["attention_act_reason"] == "any movement?"   # the fold's F10

    # the manager acting clears it even though the nudge is long past the grace
    _task_event(tmp_path, "d", "progress", at=now.isoformat())
    assert _tasks(tmp_path)["asg_" + ("d" * 32)]["attention"] is False


def test_the_human_arms_outrank_the_machine_ones_in_the_reason_order(tmp_path):
    """ATTENTION_ARMS order IS the operator's priority and dates the card: a
    row that is overdue AND escalated is a question waiting on a human, not a
    late task, so it dates from the question."""
    _dispatch(tmp_path, "e", expected_by=PAST, tx_state="failed")
    _task_event(tmp_path, "e", "escalated", at="2026-02-02T00:00:00+00:00",
                question="who owns this?", by="erlich")
    row = _tasks(tmp_path)["asg_" + ("e" * 32)]
    assert row["attention_reason"] == ["escalated", "send_failed", "overdue"]
    assert row["attention_since"] == "2026-02-02T00:00:00+00:00"


def test_the_overview_counts_the_human_arms_through_the_same_columns(tmp_path):
    """The strip reads attention off ATTENTION_ARMS_SQL, so a new arm reaches
    the header count without a second derivation (the fold's F2)."""
    _dispatch(tmp_path, "f", expected_by=FUTURE, tx_state="pane_submitted")
    before = TestClient(create_app(tmp_path, package=source_package())).get("/api/overview").json()
    assert sum(r["attention"] for r in before["data"]["fleets"]) == 0
    _task_event(tmp_path, "f", "escalated", at="2026-01-01T00:00:00+00:00",
                question="?", by="erlich")
    after = TestClient(create_app(tmp_path, package=source_package())).get("/api/overview").json()
    fleets = {r["alias"]: r for r in after["data"]["fleets"]}
    assert fleets["f"]["attention"] == 1 and fleets["f"]["overdue"] == 0


def test_a_metadata_capture_drops_the_question_but_never_the_arm(tmp_path):
    """The question is authored prose, so it is CONTENT and a metadata-mode
    fleet drops it AT THE DOOR like every other body — deliberately, rather
    than routing this one text around the policy. What must survive is the
    ARM and the person: the card still says a human is waiting and who asked,
    and reads "the question was not recorded" instead of inventing one."""
    (tmp_path / "state" / "plane").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "plane" / "capture.json").write_text('{"*": "metadata"}')
    _dispatch(tmp_path, "a", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "a", "escalated", at="2026-01-01T00:00:00+00:00",
                question="ship it without the migration?", by="erlich")
    row = _tasks(tmp_path)["asg_" + ("a" * 32)]   # explicit metadata opt-out
    assert row["attention_reason"] == ["escalated"]
    assert row["attention_by"] == "erlich"
    assert row["attention_question"] is None


# --- the M-A fold's pins (#1481) ---------------------------------------------

def test_a_nudge_cannot_erase_an_escalation(tmp_path):
    """FOLD F1, the highest-severity finding of the round. Both the escalated
    arm and `plane-lookup --escalated` hold only while `escalated` is the
    assignment's NEWEST task event — and a nudge IS a task event, so
    escalate → nudge extinguished the escalation on every surface at once,
    permanently, since nothing ever re-raises one. A nudge is an ASK, not an
    ANSWER: the ruling enumerates what clears an escalation (progress, a
    terminal report, a withdrawal, a supersede) and a nudge is not on it."""
    _full_capture(tmp_path)
    _dispatch(tmp_path, "0", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "0", "escalated", at="2026-01-01T00:00:00+00:00",
                question="ship without the migration?", by="erlich")
    _task_event(tmp_path, "0", "nudged", at="2026-01-01T00:10:00+00:00",
                reason="any movement?", by="chris")
    row = _tasks(tmp_path)["asg_" + ("0" * 32)]
    assert row["attention"] is True
    assert row["attention_reason"][0] == "escalated"
    # ...dated and quoted from the ESCALATION, not from the nudge that followed
    assert row["attention_since"] == "2026-01-01T00:00:00+00:00"
    assert row["attention_question"] == "ship without the migration?"
    assert row["attention_by"] == "erlich"
    # ...and the nudge is not lost: it rides its own columns
    assert row["nudged_at"] == "2026-01-01T00:10:00+00:00"
    assert row["nudged_by"] == "chris"
    # a REAL act still clears it
    _task_event(tmp_path, "0", "progress", at="2026-01-01T02:00:00+00:00")
    assert _tasks(tmp_path)["asg_" + ("0" * 32)]["attention"] is False


def test_the_nudge_grace_compares_instants_not_strings(tmp_path):
    """FOLD F7. `occurred_at` is stored as the emitter's own isoformat, offset
    and all, so a lexical `<` compares wall-clock DIGITS: a nudge stamped ten
    minutes ago at `-04:00` sorts before a `+00:00` cutoff hours older and
    read as long past the grace. Reproduced; the fix compares epochs."""
    from datetime import datetime, timedelta, timezone

    from claudlobby.plane.queries import NUDGE_GRACE_S

    # ten minutes ago, stamped in a -04:00 offset — well inside the grace
    at = (datetime.now(timezone(timedelta(hours=-4)))
          - timedelta(seconds=NUDGE_GRACE_S // 3)).isoformat()
    assert at.endswith("-04:00")
    _dispatch(tmp_path, "1", expected_by=FUTURE, tx_state="pane_submitted")
    _task_event(tmp_path, "1", "nudged", at=at, reason="?", by="chris")
    row = _tasks(tmp_path)["asg_" + ("1" * 32)]
    assert row["attention"] is False, "an in-grace nudge paged because of its offset"
    assert row["nudged_at"] == at and row["nudged_by"] == "chris"


def test_an_in_grace_nudge_is_shown_but_never_credited_to_another_arm(tmp_path):
    """FOLD F10 + F11. The row is OVERDUE and separately carries a nudge that
    is still inside its grace. Two facts, and they must not be merged: the
    reason line is the deadline's (which names no person), while the nudge
    rides `nudged_at`/`nudged_by` so the card can still say "nudged 3m ago by
    chris" — attention only once the grace has passed."""
    from datetime import datetime, timedelta, timezone

    from claudlobby.plane.queries import NUDGE_GRACE_S

    fresh = (datetime.now(timezone.utc)
             - timedelta(seconds=NUDGE_GRACE_S // 2)).isoformat()
    _dispatch(tmp_path, "2", expected_by=PAST, tx_state="pane_submitted")
    _task_event(tmp_path, "2", "nudged", at=fresh, reason="any movement?", by="chris")
    row = _tasks(tmp_path)["asg_" + ("2" * 32)]
    assert row["attention_reason"] == ["overdue"]
    assert row["attention_since"] == PAST          # the deadline, not the nudge
    assert row["attention_by"] is None and row["attention_question"] is None
    assert row["nudged_at"] == fresh and row["nudged_by"] == "chris"


def test_every_arm_carries_its_own_date_column(tmp_path):
    """FOLD F12: the date used to live in a second list (`EVENT_DATED_ARMS`)
    plus an if/elif ladder in the view — the shape that lets a new arm ship
    undated. Every arm now emits `<name>_at` and `since` is a lookup."""
    import sqlite3

    from claudlobby.plane.db import connect, db_path
    from claudlobby.plane.queries import (ATTENTION_ARMS, ATTENTION_ARMS_SQL,
                                          attention_arms_params)
    from claudlobby.plane import view

    _dispatch(tmp_path, "3", expected_by=PAST, tx_state="failed")
    conn: sqlite3.Connection = connect(db_path(tmp_path))
    row = conn.execute(ATTENTION_ARMS_SQL,
                       attention_arms_params(view._now_iso())).fetchone()
    conn.close()
    cols = row.keys()
    for name, _sql, _at, _window in ATTENTION_ARMS:
        assert name in cols and f"{name}_at" in cols
    # send_failed leads here, so the card dates from the DISPATCH
    got = _tasks(tmp_path)["asg_" + ("3" * 32)]
    assert got["attention_reason"][0] == "send_failed"
    assert got["attention_since"] == got["current_assignment"]["occurred_at"]


def test_the_sheet_names_every_attention_reason_and_task_state():
    """A screen gives each of these its own words, so the published list must name them all."""
    from typing import get_args

    from claudlobby.plane.queries import ATTENTION_ARMS
    from claudlobby.task_state import WorkState

    sheet = (Path(__file__).resolve().parent.parent / "documentation/architecture/front-end-contract.md").read_text()
    reasons = {name for name, _sql, _at, _window in ATTENTION_ARMS} | {"permission_pending", "permission_unavailable"}
    for word in reasons | set(get_args(WorkState)):
        assert f"`{word}`" in sheet, word
