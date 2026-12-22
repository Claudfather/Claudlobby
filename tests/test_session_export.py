"""Consumer invariants over a captured, actual 0.28 store envelope."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby import session_export as se
from claudlobby.config import load_fleet
from claudlobby.paths import Paths
from claudlobby.plane import emit_api
from claudlobby.plane.contracts import ContractViolation
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.health import scan_staged
from claudlobby.plane.ids import derive_session_uid, derive_uid
from claudlobby.plane.migrations import SCHEMA_USER_VERSION, DowngradeError
from claudlobby.plane.registry_emit import run_generate_scan
from claudlobby.plane.queue_paths import scan_spool, spool_path, staged_dir
from claudlobby.plane.schema_state import PendingMigrationError
from claudlobby.plane.spool import SpoolWriteError
from tests.conftest import constructed_env, load_lib_module
from tests.package_fixtures import git_package, source_package
from tests.plane_setup import initialize_plane

FIXTURES = Path(__file__).parent / "fixtures/claudna_export"
NOW = datetime(2026, 10, 16, tzinfo=timezone.utc)


def envelope():
    return deepcopy(json.loads((FIXTURES / "envelopes.json").read_text())[0])


@pytest.fixture
def world(tmp_path, monkeypatch, scratch_plane_env):
    root = tmp_path / "root"
    root.mkdir()
    (root / "fleet.yaml").write_text(
        "fleet:\n  name: canary\n  manager: lead\n  bots:\n    lead: {expertise: [orchestration]}\n"
    )
    for key, value in scratch_plane_env(root).items():
        monkeypatch.setenv(key, value)
    initialize_plane(root)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    run_generate_scan(paths, fleet, require_commit=True)
    store = paths.bot_runtime("lead") / "data/claudna"
    store.mkdir(parents=True)
    entry = {
        # Keep the producer's v1 record independent of the consumer under test.
        "schema": "claudna.entrypoint/1",
        "plugin_version": "0.28.0",
        "python": sys.executable,
        "entrypoint": str(store / "door.py"),
        "agent_cli": "claude",
    }
    (store / "door.py").write_text("# export door stand-in\n")
    (store / "entrypoint.json").write_text(json.dumps(entry))
    return root, paths, fleet, store


class Door:
    def __init__(self, doc=None, log=None):
        self.doc = doc or envelope()
        self.log = log if log is not None else []
        self.fail_ack = False

    def __call__(self, argv, **kwargs):
        assert kwargs["timeout"] == 60.0
        if "--ack" in argv:
            self.log.append(("ack", argv[argv.index("--sid") + 1]))
            return subprocess.CompletedProcess(
                argv, 1 if self.fail_ack else 0, "{}", ""
            )
        self.log.append(("export", argv))
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.doc), "")


class CursorDoor(Door):
    """One captured session, with observed real Plane rows at every ack call."""

    def __init__(self, doc, root):
        super().__init__(doc)
        self.db = root / "state/plane/plane.db"
        self.cursor = 0
        self.observed_acks = []

    def rows(self):
        with sqlite3.connect(self.db) as conn:
            return [
                json.loads(row[0])["data"]
                for row in conn.execute(
                    "SELECT detail FROM events WHERE kind = 'system' "
                    "AND event = 'session_summary' ORDER BY ingest_seq"
                )
            ]

    def __call__(self, argv, **kwargs):
        if "--ack" in argv:
            through = int(argv[argv.index("--through") + 1])
            observed = {"through": through, "rows": self.rows()}
            result = super().__call__(argv, **kwargs)
            observed["rc"] = result.returncode
            self.observed_acks.append(observed)
            if not result.returncode:
                self.cursor = max(self.cursor, through)
            return result
        pending = [item for item in self.doc["items"] if item["seg"] > self.cursor]
        doc = {
            **self.doc,
            "items": pending,
            "next": {pending[0]["sid"]: max(i["seg"] for i in pending)}
            if pending
            else {},
        }
        self.log.append(("export", argv))
        return subprocess.CompletedProcess(argv, 0, json.dumps(doc), "")


def export(world, door, **kwargs):
    root, paths, _, store = world
    return se.export_bot(
        root,
        "canary",
        "lead",
        store,
        run=door,
        now=NOW,
        fleet_state=paths.fleet_state,
        notify=lambda **_: {"notification": "submitted"},
        **kwargs,
    )


def state(world):
    return json.loads((world[1].fleet_state / "session-export/lead.json").read_text())


def summary_rows(root, fleet, *, bot=None):
    reader = load_lib_module("plane-readers")
    with closing(reader.connect(str(root))) as conn:
        rows = reader.fleet_events(conn, fleet, bot=bot, event_type="session_summary")
        return [reader.public(row) for row in rows]


def test_events_are_reader_visible_and_one_item_lands_before_each_session_ack(world):
    log, raw = [], []
    door = Door(log=log)

    def emit(root, rows, **kw):
        assert len(rows) == 1
        raw.extend(rows)
        log.append(("emit", rows[0]["payload"]["data"]["data"]["session_id"]))
        return emit_batch(root, rows, **kw)

    result = export(world, door, emit=emit)
    assert result.emitted == 2 and result.acked == door.doc["next"]
    assert [x[0] for x in log] == ["export", "emit", "ack", "emit", "ack"]
    assert "--include-skipped" in log[0][1]
    assert "--root" in log[0][1] and "--consumer" in log[0][1]
    for event, item in zip(raw, door.doc["items"]):
        data = event["payload"]["data"]["data"]
        assert event["event_id"] == derive_uid(
            "ev", f"session_summary:canary:{item['sid']}:{item['seg']}"
        )
        assert event["source_ref"].startswith("fleet-events:")
        assert event["payload"]["subject"] == "bot:canary/lead"
        assert (
            event["occurred_at"]
            == datetime.fromisoformat(
                item["segment"]["sealed_at"].replace("Z", "+00:00")
            ).isoformat()
        )
        assert event["observed_at"] == NOW.isoformat()
        assert data["session_uid"] == derive_session_uid(item["sid"], "claude")
    rows = summary_rows(world[0], "canary")
    assert {r["data"]["status"] for r in rows} == {"ok", "skipped"}
    ok = next(r["data"] for r in rows if r["data"]["status"] == "ok")
    assert (
        ok["session_id"] and ok["journey"]["title"] == "Local summary consumer canary"
    )
    skip = next(r["data"] for r in rows if r["data"]["status"] == "skipped")
    assert skip["skipped_reason"] == "disabled" and skip["sealed_by"] == "session_end"
    assert all(
        skip[k] is None
        for k in (
            "turns",
            "transcript_bytes",
            "journey",
            "blocks",
            "procedures",
            "producer",
        )
    )
    assert skip["prompts"] == 1
    again = export(world, door)
    assert again.duplicate == 2 and again.acked == result.acked


def test_subprocess_acks_each_cursor_again_without_duplicating_rows(world):
    root, paths, fleet, store = world
    doc = envelope()
    (store / "envelope.json").write_text(json.dumps(doc))
    door = store / "door.py"
    door.write_text(
        """import sys
from pathlib import Path

def argument(name):
    return sys.argv[sys.argv.index(name) + 1]

root = Path(argument("--root"))
with (root / "calls").open("a") as log:
    if "--ack" in sys.argv:
        print("ack", argument("--sid"), argument("--through"), file=log)
        print("{}")
    else:
        print("export", file=log)
        print((root / "envelope.json").read_text())
"""
    )

    def consume():
        return se.export_bot(root, fleet.name, "lead", store, fleet_state=paths.fleet_state)

    expected = ["export"] + [f"ack {sid} {through}" for sid, through in doc["next"].items()]
    first = consume()
    assert first.emitted == 2 and first.acked == doc["next"]
    log = store / "calls"
    assert log.read_text().splitlines() == expected
    replay = consume()
    assert replay.duplicate == 2 and replay.acked == doc["next"]
    replay_log = log.read_text()
    assert replay_log.splitlines() == expected * 2
    # Leave the last working producer callable so a cached fallback would be visible.
    record = store / "entrypoint.json"
    entry = json.loads(record.read_text())
    entry["entrypoint"] = str(store / "missing.py")
    record.write_text(json.dumps(entry))
    assert consume().skipped == "stale_entrypoint"
    assert log.read_text() == replay_log

    # This fixture has no daemon to finish a queued write after the read.
    for queue in (staged_dir(root), spool_path(root)):
        if queue.exists():
            assert os.access(queue, os.R_OK | os.X_OK), queue
    staged = scan_staged(root)
    spool = scan_spool(root)
    assert staged.state == "ok" and staged.count == 0
    assert spool.spool_state == "ok" and not spool.pending and not spool.inflight
    rows = summary_rows(root, fleet.name, bot="lead")
    assert sorted(row["data"]["status"] for row in rows) == ["ok", "skipped"]
    assert {row["data"]["session_id"] for row in rows} == set(doc["next"])
    for row in rows:
        assert row["bot"] == "lead"
        data = row["data"]
        assert data["session_uid"] == derive_session_uid(data["session_id"], "claude")


def test_replay_of_unacked_segment_does_not_wedge_new_segment(world):
    doc = envelope()
    doc["items"] = doc["items"][:1]
    doc["next"] = {doc["items"][0]["sid"]: 1}
    door = CursorDoor(doc, world[0])
    door.fail_ack = True
    first = export(world, door)
    assert first.emitted == 1 and first.failed == "ack_failed" and not first.acked
    second = deepcopy(doc["items"][0])
    second["seg"] = 2
    second["summary"]["index"] = 2
    second["summary"]["journey"]["title"] = (
        "Synthetic second segment of captured session"
    )
    doc["items"].append(second)
    doc["next"][second["sid"]] = 2
    door.fail_ack = False
    result = export(world, door)
    # A genuine seen/new mixed-batch mutant may fallback and ack: normal rows
    # must survive, so ack progress alone cannot make this replay test pass.
    assert sorted(row["seg"] for row in door.rows() if row["status"] == "ok") == [1, 2]
    assert (result.emitted, result.duplicate, result.acked[second["sid"]]) == (1, 1, 2)
    ack = door.observed_acks[-1]
    assert ack["rc"] == 0 and ack["through"] == door.cursor == 2
    assert sorted(row["seg"] for row in ack["rows"] if row["status"] == "ok") == [1, 2]
    assert state(world)["pending"] == 0
    again = export(world, door)
    assert again.emitted == 0 and again.acked == {}


def test_transient_failure_acks_only_prior_sessions(world):
    door = Door()
    sid = door.doc["items"][1]["sid"]

    def emit(root, rows, **kw):
        if rows[0]["payload"]["data"]["data"]["session_id"] == sid:
            raise sqlite3.OperationalError("temporary")
        return emit_batch(root, rows, **kw)

    result = export(world, door, emit=emit)
    assert list(result.acked) == [door.doc["items"][0]["sid"]]
    assert result.failed == "emit_failed" and state(world)["consecutive_failures"] == 1


@pytest.mark.parametrize("double", [False, True])
def test_contract_refusal_gets_own_fallback_id_and_terminal_refusal_still_acks(
    world, double
):
    ids = []

    def emit(root, rows, **kw):
        event = rows[0]
        ids.append(event["event_id"])
        if len(ids) % 2 or double:
            raise ContractViolation([{"loc": ("event_id",), "msg": "refused"}])
        assert event["payload"]["data"]["data"]["skipped_reason"] == "unexportable"
        return emit_batch(root, rows, **kw)

    door = Door()
    result = export(world, door, emit=emit)
    assert result.unexportable == 2 and result.acked == door.doc["next"]
    for i, item in enumerate(door.doc["items"]):
        assert ids[2 * i] != ids[2 * i + 1]
        assert ids[2 * i + 1] == derive_uid(
            "ev", f"session_summary_unexportable:canary:{item['sid']}:{item['seg']}"
        )
    assert ("last_unexportable" in state(world)) is double


@pytest.mark.parametrize("fallback_refused", [False, True])
def test_real_ledger_family_divergence_uses_separate_id(world, fallback_refused):
    root = world[0]
    doc = envelope()
    doc["items"] = doc["items"][:1]
    sid = doc["items"][0]["sid"]
    doc["next"] = {sid: 1}
    conn = sqlite3.connect(root / "state/plane/plane.db")
    # Keep the genuine ledger row, remove only its family fact, exactly the corruption refused by ingest.
    record, at = se.summary_record(doc["items"][0], fleet="canary", bot="lead", now=NOW)
    for fallback in [False, True] if fallback_refused else [False]:
        raw = se._system_event(
            "session_summary",
            fleet="canary",
            bot="lead",
            sid=sid,
            seg=1,
            occurred_at=at,
            observed_at=NOW,
            data=record,
            fallback=fallback,
        )
        emit_batch(root, [raw], require_commit=True)
        conn.execute("DELETE FROM events WHERE event_id = ?", (raw["event_id"],))
        conn.commit()
    conn.close()
    door = CursorDoor(doc, root)
    result = export(world, door)
    rows = door.rows()
    if fallback_refused:
        assert rows == []
        assert {"original", "fallback"} <= state(world)["last_unexportable"].keys()
    else:
        # Observe the real family row, not a fake emit/cardinality outcome.
        assert len(rows) == 1
        assert rows[0]["status"] == "skipped"
        assert rows[0]["skipped_reason"] == "unexportable"
    ack = door.observed_acks[-1]
    assert ack["rc"] == 0 and ack["through"] == door.cursor == 1
    assert ack["rows"] == rows and state(world)["pending"] == 0
    assert result.unexportable == 1 and result.acked == {sid: 1}
    assert ("last_unexportable" in state(world)) is fallback_refused


@pytest.mark.parametrize(
    "error", [PendingMigrationError, DowngradeError, SpoolWriteError]
)
@pytest.mark.parametrize("refused", ["summary", "fallback"])
def test_a_summary_the_plane_cannot_take_fails_the_tick_and_keeps_the_cursor(
    world, error, refused
):
    # The plane takes no write until it is migrated or this release upgraded,
    # nor one it can neither store nor spool (#2477): neither the summary nor
    # its fallback is at fault.
    fallbacks = []

    def emit(root, rows, **kw):
        fallbacks.append(
            rows[0]["payload"]["data"]["data"]["skipped_reason"] == "unexportable"
        )
        if refused == "fallback" and len(fallbacks) == 1:
            raise ContractViolation([{"loc": ("data",), "msg": "refused"}])
        raise error("the plane cannot take this write")

    door = Door()
    result = export(world, door, emit=emit)
    assert result.acked == {} and [step for step, _ in door.log] == ["export"]
    assert result.failed == "emit_failed"
    # A summary the plane could not take is never traded for its fallback row.
    assert fallbacks == ([False] if refused == "summary" else [False, True])
    doc = state(world)
    assert doc["consecutive_failures"] == 1
    assert doc["failure_counts"] == {"emit_failed": 1}
    assert doc["pending"] == len(door.doc["items"]) and "last_unexportable" not in doc


@pytest.mark.parametrize("plane", ["absent", "older", "newer", "full"])
def test_summary_waits_until_the_plane_can_take_it_then_lands_as_itself(
    world, plane, monkeypatch
):
    root, paths, _, store = world
    doc = envelope()
    doc["items"] = doc["items"][:1]
    sid = doc["items"][0]["sid"]
    doc["next"] = {sid: 1}
    db = root / "state/plane/plane.db"
    aside = root / "aside"
    disk = {"full": plane == "full"}
    ingest = emit_api.ingest_many

    def ingest_many(*args, **kwargs):
        if disk["full"]:
            raise sqlite3.OperationalError("database or disk is full")
        return ingest(*args, **kwargs)

    def set_version(version):
        conn = sqlite3.connect(db)
        try:
            conn.execute(f"PRAGMA user_version = {version}")
        finally:
            conn.close()

    if plane == "absent":
        aside.mkdir()
        for path in db.parent.glob("plane.db*"):
            path.rename(aside / path.name)
    elif plane == "full":
        # The write fails as on a full disk, and the real spool write fails
        # too: a file sits where the spool directory goes.
        monkeypatch.setattr(emit_api, "ingest_many", ingest_many)
        assert not spool_path(root).exists()
        spool_path(root).write_text("")
    else:
        set_version(SCHEMA_USER_VERSION + (1 if plane == "newer" else -1))
    door, acks, pages = CursorDoor(doc, root), [], []

    def run(argv, **kwargs):
        if "--ack" in argv:
            acks.append(argv[argv.index("--through") + 1])
        return door(argv, **kwargs)

    def tick(minutes):
        return se.export_bot(
            root,
            "canary",
            "lead",
            store,
            run=run,
            now=NOW + timedelta(minutes=minutes),
            fleet_state=paths.fleet_state,
            notify=lambda **kw: pages.append(kw) or {"notification": "submitted"},
        )

    for n in range(se.STALL_AFTER):
        result = tick(n)
        assert acks == [] and result.acked == {} and door.cursor == 0
        assert result.failed == "emit_failed"
    assert state(world)["pending"] == 1
    assert [(page["level"], page["event"]) for page in pages] == [
        ("alert", "export_stalled")
    ]
    if plane == "absent":
        for path in aside.iterdir():
            path.rename(db.parent / path.name)
    elif plane == "full":
        disk["full"] = False
        spool_path(root).unlink()
    else:
        set_version(SCHEMA_USER_VERSION)
    result = tick(se.STALL_AFTER)
    assert result.failed is None and result.acked == {sid: 1}
    assert acks == ["1"] and door.cursor == 1
    # The summary itself landed, not its unexportable fallback.
    assert [(row["status"], row["skipped_reason"]) for row in door.rows()] == [
        ("ok", None)
    ]
    assert "stall" not in state(world)


@pytest.mark.parametrize(
    "reason,change",
    [
        ("no_entrypoint", "missing"),
        ("unknown_schema", {"schema": "bad"}),
        ("old_entrypoint", {"plugin_version": None}),
        ("old_entrypoint", {"plugin_version": "0.27.9"}),
        ("stale_entrypoint", {"entrypoint": "/nonexistent/store"}),
    ],
)
def test_skip_reasons_are_not_failures(world, reason, change):
    path = world[3] / "entrypoint.json"
    if change == "missing":
        path.unlink()
    else:
        doc = json.loads(path.read_text())
        doc.update(change)
        path.write_text(json.dumps(doc))

    def never(*_, **__):
        raise AssertionError("must not guess or run a cached door")

    result = export(world, never)
    assert result.skipped == reason and state(world)["last_skip"] == reason
    assert not state(world).get("consecutive_failures")


@pytest.mark.parametrize("failure", ["timeout", "exit", "json", "shape"])
def test_export_failures_have_own_counters(world, failure):
    def run(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 60)
        return subprocess.CompletedProcess(
            argv,
            1 if failure == "exit" else 0,
            "garbage" if failure == "json" else "{}",
            "",
        )

    result = export(world, run)
    reason = "export_timeout" if failure == "timeout" else "export_failed"
    assert result.failed == reason and state(world)["failure_counts"][reason] == 1


def test_stall_record_and_page_retry_independently_then_rearm(world):
    calls, pages = [], []

    def broken(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)

    def emit(root, rows, **kw):
        calls.append(rows[0])
        if len(calls) == 1:
            raise OSError("record down")
        return emit_batch(root, rows, **kw)

    def notify(**kw):
        pages.append(kw)
        return {"notification": "submitted"}

    root, paths, _, store = world
    for n in range(5):
        se.export_bot(
            root,
            "canary",
            "lead",
            store,
            run=broken,
            now=NOW + timedelta(minutes=n),
            emit=emit,
            notify=notify,
            fleet_state=paths.fleet_state,
        )
    assert len(calls) == 2 and len(pages) == 1 and pages[0]["level"] == "alert"
    assert calls[0]["event_id"] == calls[1]["event_id"]
    assert calls[1]["payload"]["event"] == "export_stalled"
    assert state(world)["stall"] == {
        "since": NOW.isoformat(),
        "recorded": True,
        "notified": True,
    }
    export(world, Door())
    assert "stall" not in state(world)


def test_page_failure_is_retried_without_rerecording(world):
    calls = []

    def notify(**kw):
        calls.append(kw)
        return {"notification": "failed" if len(calls) == 1 else "submitted"}

    state_doc = {"last_tick": NOW.isoformat(), "consecutive_failures": 3}
    emits = []

    def emit(*a, **kw):
        emits.append(a)
        return [SimpleNamespace(status="spooled")]

    for _ in range(3):
        se.report_stall(world[0], "canary", "lead", state_doc, emit=emit, notify=notify)
    assert len(calls) == 2 and len(emits) == 1


def test_bounded_nested_journey_and_skipped_fallback_times():
    item = envelope()["items"][0]
    item["summary"]["journey"].update(
        arc=[{"step": "x" * 50000, "result": "é" * 50000}] * 200,
        done=[{"text": "é" * 50000}] * 200,
        next=[{"text": "é" * 50000}] * 200,
        in_progress=[{"text": "é" * 50000}] * 200,
    )
    record, _ = se.summary_record(item, fleet="canary", bot="lead", now=NOW)
    assert len(json.dumps(record, ensure_ascii=False).encode()) <= se.DATA_CAP_BYTES
    assert json.loads(json.dumps(record))["journey"]["title"]
    item["session"].pop("agent_cli")
    item["segment"]["sealed_at"] = "invalid"
    record, at = se.summary_record(item, fleet="canary", bot="lead", now=NOW)
    assert (
        at == NOW
        and record["sealed_at"] == "invalid"
        and record["agent_cli"] == "claude"
    )


def test_dry_run_runs_export_without_state_emit_or_ack(world):
    door = Door()
    result = export(
        world, door, dry_run=True, emit=lambda *a, **kw: pytest.fail("dry-run emitted")
    )
    assert len(result.records) == 2 and not result.acked and len(door.log) == 1
    assert not (world[1].fleet_state / "session-export/lead.json").exists()


def test_session_export_defaults_and_timer_opt_out(tmp_path):
    from claudlobby.composer import compose_fleet, compose_fleet_timers

    manifest = tmp_path / "fleet.yaml"
    manifest.write_text(
        "fleet:\n  name: canary\n  service_prefix: com.canary\n  manager: lead\n"
        "  bots:\n    lead: {expertise: [orchestration], channels: []}\n"
    )
    (tmp_path / ".env").write_text("SESSION_EXPORT_ENABLED=0\n")
    fleet, merged = load_fleet(manifest)
    paths = Paths(root=tmp_path, package=git_package(tmp_path))
    compose_fleet(fleet, paths)
    compose_fleet_timers(fleet, paths, merged)
    lead = paths.bot_runtime("lead")
    conf = (lead / "bot.conf").read_text()
    settings = (lead / ".claude/settings.local.json").read_text()
    assert 'export CLAUDNA_STATE_DIR="$BOT_DIR/data/claudna"' in conf.splitlines()
    assert "export CLAUDNA_SESSION_SUMMARY=0" in conf.splitlines()
    assert "export CLAUDNA_PRECOMPACT_REFLECT=0" in conf.splitlines()
    for retired in ("SESSION_DIGEST", "transcript-digest"):
        assert retired not in conf and retired not in settings
    config = json.loads(settings)
    assert config["skillOverrides"] == {"auto-mode-setup": "off"}
    assert config["autoCompactWindow"] == 700000 and "modelSettings" not in config
    timer = tmp_path / "runtime/fleet/timers/com.canary.session-export.service"
    assert "Environment=SESSION_EXPORT_ENABLED=0" in timer.read_text().splitlines()


def test_off_tick_is_loud_and_runs_nothing(tmp_path, test_cli, scratch_plane_env):
    # The global Plane silencer returns first. Leave it off to exercise the fleet switch.
    result = subprocess.run(
        [test_cli, "--root", tmp_path, "_session-export-tick", "canary"],
        env=constructed_env(SESSION_EXPORT_ENABLED="0", **scratch_plane_env(tmp_path)),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "session-export: OFF here (SESSION_EXPORT_ENABLED=0); nothing is exported"
    ]


def test_doctor_missing_invalid_stalled_stale_and_skip(world):
    from claudlobby.doctor import DoctorReport, check_session_export

    root, paths, fleet, _ = world
    report = DoctorReport()
    check_session_export(fleet, paths, report)
    assert not report.checks
    p = paths.fleet_state / "session-export/lead.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[")
    report = DoctorReport()
    check_session_export(fleet, paths, report)
    assert report.checks[0].status == "warn"
    p.write_text(
        json.dumps(
            {
                "consecutive_failures": 3,
                "pending": 1,
                "last_ack_at": "2020-01-01T00:00:00Z",
                "last_failure": "export_timeout",
                "last_skip": "stale_entrypoint",
            }
        )
    )
    report = DoctorReport()
    check_session_export(fleet, paths, report)
    assert [(c.name, c.status) for c in report.checks] == [
        ("session-export-stalled", "warn"),
        ("session-export-cursor-age", "warn"),
        ("session-export", "pass"),
    ]
    assert "stale_entrypoint" in report.checks[-1].detail


def test_offline_captured_envelope_matches_vendored_contract():
    from claudlobby.conformance import export_schema_errors

    schema = json.loads(
        (Path(se.__file__).parent / "contracts/claudna-export.schema.json").read_text()
    )
    for doc in json.loads((FIXTURES / "envelopes.json").read_text()):
        assert export_schema_errors(doc, schema) == []
        bad = deepcopy(doc)
        del bad["items"][0]["segment"]["counts"]["prompts"]
        assert export_schema_errors(bad, schema)
        bad = deepcopy(doc)
        bad["items"][0]["seg"] = "1"
        assert export_schema_errors(bad, schema)


def test_spooled_events_are_durable_enough_to_ack(world):
    calls = []

    def emit(root, rows, **kw):
        calls.append(rows)
        return [SimpleNamespace(status="spooled")]

    result = export(world, Door(), emit=emit)
    assert result.spooled == 2 and len(calls) == 2 and len(result.acked) == 2


def test_skip_breaks_consecutive_failure_count(world):
    def broken(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)

    export(world, broken)
    export(world, broken)
    p = world[3] / "entrypoint.json"
    saved = p.read_text()
    p.unlink()
    assert export(world, broken).skipped == "no_entrypoint"
    p.write_text(saved)
    export(world, broken)
    assert state(world)["consecutive_failures"] == 1 and "stall" not in state(world)


def test_block_tally_uses_home_and_preserves_producer(world):
    item = envelope()["items"][0]
    item["summary"]["blocks"] = [
        {"home": "lessons"},
        {"home": "lessons"},
        {"home": "decisions"},
    ]
    record, _ = se.summary_record(item, fleet="canary", bot="lead", now=NOW)
    assert record["blocks"] == {"count": 3, "kinds": {"lessons": 2, "decisions": 1}}
    assert record["producer"] == item["summary"]["producer"]


def test_private_tick_json_and_malformed_call(monkeypatch, capsys):
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
    from claudlobby.__main__ import main

    root = Path("/example")
    selected = SimpleNamespace(
        paths=SimpleNamespace(
            root=root, fleet_state=root / "runtime", bot_runtime=lambda b: root / b
        ),
        fleet=SimpleNamespace(name="canary", bots={"lead": None}),
    )
    monkeypatch.setattr(
        "claudlobby.operation_context.resolve_operation_scope",
        lambda **kw: (selected, None),
    )
    monkeypatch.setattr(
        se, "export_bot", lambda *a, **kw: se.BotOutcome("lead", acked={"sid": 1})
    )
    assert main(["_session-export-tick", "canary", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["fleet"] == "canary" and result["bots"][0]["acked"] == {"sid": 1}
    with pytest.raises(SystemExit) as exc:
        main(["_session-export-tick"])
    assert exc.value.code == 2


@pytest.mark.parametrize("fleet_setting", [None, "0", "1"], ids=["default", "off", "on"])
def test_tick_estate_silencer_never_exports_or_acks(monkeypatch, capsys, fleet_setting):
    from claudlobby.commands.session_export import tick

    if fleet_setting is None:
        monkeypatch.delenv("SESSION_EXPORT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("SESSION_EXPORT_ENABLED", fleet_setting)
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")
    assert tick(SimpleNamespace()) == 0
    assert "PLANE_EMIT_DISABLED=1" in capsys.readouterr().out


def test_export_contract_absent_skip_and_schema_drift(tmp_path):
    from claudlobby.conformance import check_export_contract

    code, detail = check_export_contract(tmp_path / "absent")
    assert code == 0 and detail.startswith("SKIP")
    clone = tmp_path / "clone"
    source = clone / "lib/claudna/session_store/schemas"
    source.mkdir(parents=True)
    (source / "export.schema.json").write_text("{}")
    code, detail = check_export_contract(clone)
    assert code == 1 and "differs from checkout" in detail


@pytest.mark.parametrize("failure_phase", ["emit", "ack"])
def test_progress_in_one_session_does_not_hide_another_sessions_repeated_failure(
    world, failure_phase
):
    root, paths, _, store = world
    doc = envelope()
    a, b = doc["items"]
    a_sid, b_sid = a["sid"], b["sid"]
    pages = []
    failing = True

    def emit(root, rows, **kwargs):
        data = rows[0]["payload"]["data"]["data"]
        if failing and failure_phase == "emit" and data.get("session_id") == b_sid:
            raise sqlite3.OperationalError("session B temporarily unavailable")
        return emit_batch(root, rows, **kwargs)

    def notify(**kwargs):
        pages.append(kwargs)
        return {"notification": "submitted"}

    def drive(tick, *, b_seg=1):
        a["seg"] = tick + 1
        b["seg"] = b_seg
        doc["next"] = {a_sid: tick + 1, b_sid: b_seg}
        door = Door(doc)

        def run(argv, **kwargs):
            if (
                failing
                and failure_phase == "ack"
                and "--ack" in argv
                and argv[argv.index("--sid") + 1] == b_sid
            ):
                return subprocess.CompletedProcess(
                    argv, 1, "{}", "temporary ack failure"
                )
            return door(argv, **kwargs)

        return se.export_bot(
            root,
            "canary",
            "lead",
            store,
            run=run,
            now=NOW + timedelta(minutes=tick),
            emit=emit,
            notify=notify,
            fleet_state=paths.fleet_state,
        )

    # A's cursor genuinely advances every tick while B remains unacked.
    for tick in range(3):
        result = drive(tick)
        assert result.acked == {a_sid: tick + 1}
        assert result.failed == f"{failure_phase}_failed"
    stalled = state(world)
    assert stalled["consecutive_failures"] == 3
    assert stalled["failure_since"] == NOW.isoformat()
    assert stalled["last_ack_at"] == (NOW + timedelta(minutes=2)).isoformat()
    assert stalled["stall"]["recorded"] and stalled["stall"]["notified"]
    assert len(pages) == 1

    # Only a tick that completes all sessions clears the failure and stall.
    failing = False
    recovered = drive(3)
    assert recovered.acked == {a_sid: 4, b_sid: 1}
    healthy = state(world)
    assert healthy["consecutive_failures"] == 0
    assert healthy["failure_since"] is None and healthy["last_failure"] is None
    assert "stall" not in healthy and len(pages) == 1

    # A later three-tick failure is a new stall, despite A continuing to ack.
    failing = True
    for tick in range(4, 7):
        drive(tick, b_seg=2)
    assert state(world)["consecutive_failures"] == 3
    assert state(world)["stall"]["since"] == (NOW + timedelta(minutes=4)).isoformat()
    assert len(pages) == 2


def test_bound_trims_without_copying_or_mutating_unbounded_journey():
    import tracemalloc

    record, _ = se.summary_record(
        envelope()["items"][0], fleet="canary", bot="lead", now=NOW
    )
    long_text = "x" * 50_000
    journey = record["journey"]
    journey["arc"] = [{"step": long_text, "result": long_text} for _ in range(200)]
    journey["done"] = [{"text": long_text} for _ in range(200)]
    source_chars = 600 * len(long_text)
    tracemalloc.start()
    try:
        bounded = se.bound(record)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # A deliberately wide relative budget catches an entire pre-trim JSON copy,
    # without depending on allocator details or the time this machine takes.
    assert peak < source_chars // 4
    assert bounded is not record and bounded["journey"] is not journey
    assert bounded["journey"]["arc"] is not journey["arc"]
    assert len(journey["arc"]) == len(journey["done"]) == 200
    assert journey["arc"][0] == {"step": long_text, "result": long_text}
    assert journey["done"][0] == {"text": long_text}
    assert len(json.dumps(bounded).encode()) <= se.DATA_CAP_BYTES


def test_interleaved_items_keep_next_session_order_and_each_item_order(world):
    doc = envelope()
    a, b = doc["items"]
    a2 = deepcopy(a)
    a2["seg"] = 2
    doc["items"] = [a, b, a2]
    doc["next"] = {b["sid"]: 1, a["sid"]: 2}
    operations = []
    door = Door(doc)

    def run(argv, **kwargs):
        if "--ack" in argv:
            operations.append(("ack", argv[argv.index("--sid") + 1]))
        return door(argv, **kwargs)

    def emit(root, rows, **kwargs):
        assert len(rows) == 1
        data = rows[0]["payload"]["data"]["data"]
        operations.append(("emit", data["session_id"], data["seg"]))
        return emit_batch(root, rows, **kwargs)

    result = export(world, run, emit=emit)
    assert not result.failed and result.records == ()
    assert operations == [
        ("emit", b["sid"], 1),
        ("ack", b["sid"]),
        ("emit", a["sid"], 1),
        ("emit", a["sid"], 2),
        ("ack", a["sid"]),
    ]


def test_native_export_evidence_distinguishes_output_empty_and_skipped(tmp_path, monkeypatch):
    from claudlobby.commands.session_export import tick

    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
    monkeypatch.delenv("SESSION_EXPORT_ENABLED", raising=False)
    rows = [se.BotOutcome("one", emitted=1, acked={"private": 1}),
            se.BotOutcome("two", duplicate=1, acked={"private": 2}), se.BotOutcome("empty", acked={}),
            se.BotOutcome("skip", skipped="no_entrypoint"), se.BotOutcome("fail", failed="ack_failed"),
            se.BotOutcome("unacked", emitted=1), se.BotOutcome("queued", spooled=1),
            se.BotOutcome("refused", unexportable=1)]
    selected = SimpleNamespace(paths=SimpleNamespace(root=tmp_path, fleet_state=tmp_path,
                               bot_runtime=lambda name: tmp_path / name),
                               fleet=SimpleNamespace(name="studio", bots=[row.bot for row in rows]))
    monkeypatch.setattr("claudlobby.operation_context.resolve_operation_scope", lambda **kw: (selected, None))
    monkeypatch.setattr(se, "export_bot", lambda *a, **kw: rows.pop(0))
    with (tmp_path / "result").open("w+") as result:
        os.set_inheritable(result.fileno(), True)
        monkeypatch.setenv("CLAUDLOBBY_UNIT_STARTED", f"{os.getpid()} 1")
        monkeypatch.setenv("CLAUDLOBBY_JOB_FD", str(result.fileno()))
        assert tick(SimpleNamespace(root=tmp_path, tick_fleet="studio", dry_run=False, json=True)) == 0
        result.seek(0)
        assert result.read() == "+one\n+two\nempty\ndone\n"
