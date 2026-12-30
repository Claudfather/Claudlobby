"""Tests for the claudlobby events subcommand — the plane, and nothing else
(F18 closure, R2b).

Every fixture lands its events on a plane under a throwaway root the way the
door does (`_land`: a system event with the `fleet-events:` provenance and a
{source, legacy_ts, data} detail); the reader renders them back as the rows
the retired files held, so the assertions are the old suite's.

Deleted with the files (their subject no longer exists):
TestCollectEvents.test_skips_malformed_json (ingest validates the detail; a
truncated one is disclosed — the renderer's pin lives in
test_plane_cutover_events), TestFleetLedger.test_absent_ledger_is_harmless,
TestEventCoverageIsStatedNotAssumed (five tests: a coverage floor over file
sources), TestUnlistableDirectorySources (three) and
test_late_enumeration_failure_lands_in_unreadable_coverage. The one
unreachable state left is the plane's, and it REFUSES (rc 3) rather than
stating a floor: partial data was worth having when the sources were files;
the plane is one source, reachable or not.
"""

from __future__ import annotations

import sqlite3
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from claudlobby.commands.events import (
    collect_plane_events,
    format_event_table,
    plane_events_conn,
)
from tests.package_fixtures import source_package
from claudlobby.paths import Paths
from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from tests.plane_fixtures import F, _scene, plan_steps
from tests.plane_setup import initialize_plane
from tests.plane_fixtures import _env as plane_env
from tests.test_plane_events_door import _drop_plane, _events_cmd, _land, _rows


@pytest.fixture
def scene(tmp_path):
    """The old fixture's four rows for `alpha`, on the plane."""
    root, paths, _, _ = _scene(tmp_path)
    _land(root, "alpha", "session_missing", "2026-06-10T10:00:00-04:00", {"session": "alpha"})
    _land(root, "alpha", "service_down", "2026-06-10T10:05:00-04:00",
          {"unit": "com.test.eng.alpha", "state": "failed"})
    _land(root, "alpha", "tool_call", "2026-06-10T10:10:00-04:00",
          {"tool": "Read", "event": "PreToolUse"}, source="vitals")
    _land(root, "alpha", "keepalive", "2026-06-10T10:15:00-04:00", {"state": "IDLE"}, source="keepalive")
    return root, paths


def _collect(paths, **kw):
    conn, note = plane_events_conn(paths)
    assert conn is not None, note
    try:
        return collect_plane_events(conn, paths, **kw)
    finally:
        conn.close()


class TestCollectPlaneEvents:
    def test_collects_all_events(self, scene):
        _root, paths = scene
        assert len(_collect(paths)) == 4

    def test_filter_by_type(self, scene):
        _root, paths = scene
        events = _collect(paths, event_type="service_down")
        assert len(events) == 1
        assert events[0]["type"] == "service_down"

    def test_filter_by_bot(self, scene):
        _root, paths = scene
        assert len(_collect(paths, bot="alpha")) == 4
        assert len(_collect(paths, bot="ALPHA")) == 4          # the alias compare is case-insensitive

    def test_filter_by_bot_no_match(self, scene):
        _root, paths = scene
        assert _collect(paths, bot="nonexistent") == []

    def test_filter_by_source(self, scene):
        _root, paths = scene
        assert len(_collect(paths, source="pulse")) == 2

    def test_filter_critical_only(self, scene):
        _root, paths = scene
        types = {e["type"] for e in _collect(paths, critical_only=True)}
        assert "tool_call" not in types
        assert "keepalive" not in types
        assert "session_missing" in types
        assert "service_down" in types

    def test_filter_critical_only_includes_bridge_and_lifecycle_failures(self, tmp_path):
        """bridge_down/reload_failed/restart_failed are emit_failure_alert events —
        operator-actionable, so they must surface under --critical like
        service_down. On the plane that is the registry's severity, stamped at
        ingest — one definition for the CLI, brief and fleet-pulse."""
        root, paths, _, _ = _scene(tmp_path)
        for i, t in enumerate(("bridge_down", "reload_failed", "restart_failed", "send_miss")):
            _land(root, "alpha", t, f"2026-07-06T10:0{i}:00-04:00", {}, source="s")
        types = {e["type"] for e in _collect(paths, critical_only=True)}
        assert types == {"bridge_down", "reload_failed", "restart_failed"}
        # send_miss is informational (emit_fleet_notice), not operator-actionable
        assert SYSTEM_EVENT_SEVERITY["send_miss"] != "critical"

    def test_events_sorted_by_timestamp(self, scene):
        _root, paths = scene
        timestamps = [e["ts"] for e in _collect(paths)]
        assert timestamps == sorted(timestamps)

    def test_the_rows_are_the_legacy_shape_and_nothing_private_leaks(self, scene):
        _root, paths = scene
        row = _collect(paths, event_type="session_missing")[0]
        assert row == {"ts": "2026-06-10T14:00:00Z", "ts_local": "2026-06-10T10:00:00-04:00", "bot": "alpha", "type": "session_missing",
                       "source": "pulse", "data": {"session": "alpha"}}

    def test_a_fleet_with_no_events_yet_is_an_honest_empty(self, tmp_path):
        """A reachable plane that holds no fleet event for the fleet: nothing
        — rc 0 and "No events found." — because the instrument was reached
        and found nothing, the one case that line is true for."""
        root, paths, _, _ = _scene(tmp_path)               # dispatches and reports, no fleet event
        assert _collect(paths) == []
        r = _events_cmd(root)
        assert r.returncode == 0 and "No events found." in r.stdout


class TestFleetLevelRows:
    """Events that outlive — or never had — a bot dir: a spin-down receipt
    exists precisely to survive the directory it documents. On the plane they
    anchor on the FLEET and render as bot `fleet`; --bot keys on the row."""

    def test_fleet_rows_are_collected_and_filtered(self, scene):
        root, paths = scene
        _land(root, "alpha", "bot_teardown_started", "2026-06-10T09:00:00-04:00",
              {"action": "spin-down --purge", "actor": "clog"}, source="spin-down")
        _land(root, "fleet", "reload_failed", "2026-06-10T09:30:00-04:00", {}, source="reload")
        assert len(_collect(paths)) == 6                            # 4 + the receipt + the fleet row
        only = _collect(paths, event_type="reload_failed")
        assert len(only) == 1 and only[0]["bot"] == "fleet"
        mine = _collect(paths, bot="alpha")
        assert {e["bot"] for e in mine} == {"alpha"}
        assert any(e["type"] == "bot_teardown_started" for e in mine)
        assert [e["type"] for e in _collect(paths, bot="fleet")] == ["reload_failed"]


class TestFormatEventTable:
    def test_table_output(self, scene):
        _root, paths = scene
        output = format_event_table(_collect(paths))
        assert "alpha" in output
        assert "session_missing" in output
        assert "TIME" in output

    def test_no_events(self):
        assert format_event_table([]) == "No events found."

    def test_detail_truncation(self):
        ev = {
            "ts": "2026-06-10T14:00:00Z",
            "bot": "alpha",
            "type": "test",
            "source": "test",
            "data": {"detail": "x" * 100},
        }
        output = format_event_table([ev])
        assert "..." in output


class TestPlaneEventsConn:
    """The one contract brief consumes: (conn, None) when the plane can
    answer, (None, why) when it cannot — and NEVER a flag or a declaration
    in between (F18 closure, R2b)."""

    def test_a_reachable_plane_opens_without_any_flag(self, scene, monkeypatch):
        _root, paths = scene
        conn, note = plane_events_conn(paths)
        assert conn is not None and note is None
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1   # read-only, structurally
        conn.close()

    def test_no_fleet_named_is_refused(self, scene):
        root, _paths = scene
        conn, note = plane_events_conn(Paths(root=root, fleet_dir=None, package=source_package()))
        assert conn is None and "no fleet is named" in note

    def test_no_db_is_refused(self, tmp_path):
        root = tmp_path / "root"
        (root / "local" / F).mkdir(parents=True)
        conn, note = plane_events_conn(Paths(root=root, fleet_dir=root / "local" / F, package=source_package()))
        assert conn is None and "no plane db" in note

    def test_a_schema_less_db_is_refused(self, tmp_path):
        root = tmp_path / "root"
        (root / "local" / F).mkdir(parents=True)
        (root / "state" / "plane").mkdir(parents=True)
        with sqlite3.connect(root / "state" / "plane" / "plane.db") as c:
            c.execute("CREATE TABLE x (a)")
        conn, note = plane_events_conn(Paths(root=root, fleet_dir=root / "local" / F, package=source_package()))
        assert conn is None and note

    def test_a_fleet_the_plane_never_saw_is_refused_not_quiet(self, scene):
        root, _paths = scene
        conn, note = plane_events_conn(Paths(root=root, fleet_dir=root / "local" / "ghost", package=source_package()))
        assert conn is None and "no bot of fleet 'ghost'" in note

    def test_an_empty_plane_root_refuses_rather_than_creating_a_db(self, tmp_path):
        """A read door on a typo'd root must not open an empty plane and
        report everything missing (the J1 exists-before-connect finding)."""
        root, _paths, _, _ = _scene(tmp_path)                         # a real plane, then the wrong root
        wrong = tmp_path / "elsewhere"
        (wrong / "local" / F).mkdir(parents=True)
        conn, note = plane_events_conn(Paths(root=wrong, fleet_dir=wrong / "local" / F, package=source_package()))
        assert conn is None and "no plane db" in note
        assert not (wrong / "state" / "plane" / "plane.db").exists()
        assert (root / "state" / "plane" / "plane.db").exists()


class TestTheCommandRefuses:
    def test_an_unreachable_plane_is_rc_3_with_nothing_on_stdout(self, scene):
        """"No events found." over an instrument that could not be reached
        is a claim about the estate drawn from nothing — the #1216 class."""
        root, _paths = scene
        assert _rows(_events_cmd(root, "--json"))                          # reachable: rows
        _drop_plane(root)
        gone = _events_cmd(root, "--json")
        assert gone.returncode == 6 and gone.stdout
        assert "no plane db" in gone.stdout
        table = _events_cmd(root)
        assert table.returncode == 6 and table.stdout == ""                # the table mode refuses the same way

    def test_a_missing_bots_dir_is_not_a_gate_any_more(self, tmp_path):
        """The files' first gate ("No bots directory", rc 1) guarded a walk
        that no longer happens; the plane's identity probe is the gate."""
        root, paths, _, _ = _scene(tmp_path)
        assert not paths.runtime_bots.exists()
        _land(root, "w1", "session_missing", "2026-09-03T10:00:00Z", {"session": "w1"})
        rows = _rows(_events_cmd(root, "--json"))
        assert [(r["bot"], r["type"]) for r in rows] == [("w1", "session_missing")]


def test_the_window_the_docs_print_is_served(tmp_path):
    """#1896. The fleet-pulse skill and the fleet-observability protocol tell
    every manager to run `events --since 24h --json`, and argparse refused the
    flag (rc 2). Registering it is not enough on its own: the reader takes only
    an ISO instant, so a bare `24h` reached it as text and came back as
    UNREACHABLE (rc 3). This is the skill's command, verbatim: the window has
    to reach the reader as an instant, and the coverage line has to name it."""
    root, _paths, _, _ = _scene(tmp_path)
    now = datetime.now(timezone.utc)
    _land(root, "w1", "session_missing", (now - timedelta(hours=48)).isoformat(), {"session": "w1"})
    _land(root, "w1", "service_down", (now - timedelta(minutes=10)).isoformat(), {"unit": "w1"})
    r = _events_cmd(root, "--since", "24h", "--json")
    assert [e["type"] for e in _rows(r)] == ["service_down"]
    assert "24h window" in json.loads(r.stdout)["data"]["coverage"]


@pytest.mark.parametrize("asked", [{"event_type": "service_down"}, {"descending": True, "limit": 4}, {"bot": "alpha"}],
                         ids=["bot.status", "event.list", "brief"])
def test_a_window_is_sought_by_its_start_and_not_filtered_from_the_whole_history(tmp_path, asked):
    """An index holds a fleet's system events by time. The window's start reaches it only as a plain
    bound: behind `? IS NULL OR …` every event the fleet ever recorded is read first."""
    from claudlobby.paths import load_lib_module
    root, paths, _, _ = _scene(tmp_path)
    # In UTC, as every event is stamped: the start is compared with the stored time as text.
    _land(root, "alpha", "session_missing", "2026-06-10T14:00:00Z", {"session": "alpha"})
    _land(root, "alpha", "service_down", "2026-06-10T14:05:00Z", {"unit": "com.test.eng.alpha", "state": "failed"})
    _land(root, "alpha", "keepalive", "2026-06-10T14:15:00Z", {"state": "IDLE"}, source="keepalive")
    reader = load_lib_module(paths.lib, "plane-readers.py")
    conn, note = plane_events_conn(paths)
    assert conn is not None, note
    try:
        everything = reader.fleet_events(conn, F, **asked)
        start = next(row for row in everything if row["type"] == "service_down")["_occurred_at"]
        sent: list[str] = []
        conn.set_trace_callback(lambda sql: sent.append(sql) if "fleet-events:%" in sql else None)
        window = reader.fleet_events(conn, F, since=start, **asked)
        conn.set_trace_callback(None)
        [query] = sent
        [step] = plan_steps(conn, query, (), "e")
    finally:
        conn.close()
    assert step.endswith("idx_events_fleet_system (fleet_uid=? AND occurred_at>?)"), step
    # the start belongs to the window, and what lies before it does not
    assert window == [row for row in everything if row["_occurred_at"] >= start]
    kinds = {row["type"] for row in window}
    assert "service_down" in kinds and "session_missing" not in kinds


def test_event_list_pages_stable_ids_and_rejects_changed_filter_cursor(scene):
    root, _paths = scene
    first = json.loads(_events_cmd(root, "--json", "--limit", "2").stdout)
    assert first["schema_version"] == 1 and first["command"] == "event.list"
    assert len(first["data"]["items"]) == 2 and first["data"]["next_cursor"]
    assert all(item["event_id"] and item["fleet"] == F for item in first["data"]["items"])
    second = json.loads(_events_cmd(root, "--json", "--limit", "2", "--cursor",
                                    first["data"]["next_cursor"]).stdout)
    assert len(second["data"]["items"]) == 2 and second["data"]["next_cursor"] is None
    assert {item["event_id"] for item in first["data"]["items"]}.isdisjoint(
        item["event_id"] for item in second["data"]["items"])
    wrong = _events_cmd(root, "--json", "--type", "service_down", "--cursor",
                        first["data"]["next_cursor"])
    assert wrong.returncode == 2 and json.loads(wrong.stdout)["error"]["code"] == "invalid_argument"

    # The reader must bound the SQL result before rendering, including its
    # qualifying filters; a Python slice after a full history scan is not a page.
    from claudlobby.paths import load_lib_module
    reader = load_lib_module(_paths.lib, "plane-readers.py")
    conn, note = plane_events_conn(_paths)
    assert conn is not None, note
    statements = []
    try:
        conn.set_trace_callback(statements.append)
        page = reader.fleet_events(conn, F, source="pulse", critical_only=True,
                                   descending=True, limit=2)
    finally:
        conn.close()
    assert len(page) == 2
    query = next(sql for sql in statements if "fleet-events:%" in sql)
    assert "e.severity = 'critical'" in query
    assert "json_extract(e.detail, '$.source')" in query
    assert "ORDER BY e.occurred_at DESC, e.ingest_seq DESC LIMIT 2" in query


@pytest.mark.parametrize("revision", ["b" * 40, None])
def test_generated_fleet_event_scope_matches_explicit_with_root_manifest(scene, monkeypatch, capsys, revision):
    from dataclasses import replace
    from claudlobby import context
    from claudlobby.__main__ import main

    root, _paths = scene
    (root / "fleet.yaml").write_text("fleet:\n  name: rootfleet\n  bots: {}\n")
    package = replace(source_package(), source_revision=revision)
    monkeypatch.setattr(context, "get_resources", lambda: package)
    monkeypatch.setenv("FLEET_NAME", F)

    def call(*selector):
        assert main(["--root", str(root), *selector, "--json", "event", "list", "--limit", "2"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["schema_version"] == 1 and result["command"] == "event.list" and result["ok"]
        return result["data"]

    session = call()
    explicit = call("--fleet", F)
    assert session == explicit
    assert session["source_revision"] == revision
    assert session["items"] and all(row["fleet"] == F for row in session["items"])


def test_event_list_invalid_root_is_one_schema_result(tmp_path):
    bad_root = tmp_path / "not-a-directory"
    bad_root.write_text("not a root")
    result = subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(bad_root),
                             "--fleet", F, "--json", "event", "list"],
                            capture_output=True, text=True, env=plane_env(tmp_path), timeout=60)
    assert result.returncode == 2
    body = json.loads(result.stdout)
    assert body["schema_version"] == 1 and body["command"] == "event.list"
    assert body["error"]["code"] == "invalid_argument"
    assert "Traceback" not in result.stderr


def test_event_show_uses_stable_id_and_exact_fleet_scope(scene):
    from claudlobby.plane.emit_api import emit_batch

    root, _paths = scene
    foreign = emit_batch(root, [{"event_type": "system", "emitter": "test", "fleet": "other-fleet",
                                 "source_ref": "fleet-events:sha:" + "f" * 32,
                                 "payload": {"event": "session_missing", "subject_kind": "fleet",
                                             "subject": "other-fleet",
                                             "data": {"source": "test", "legacy_ts": "2026-06-10T11:00:00Z",
                                                      "data": {"reason": "foreign"}}}}])[0].event_id

    def show(event_id):
        return subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(root),
                               "--fleet", F, "--json", "event", "show", event_id],
                              capture_output=True, text=True, env=plane_env(root), timeout=60)

    own = _collect(_paths, event_type="service_down")[0]
    with plane_events_conn(_paths)[0] as conn:
        from claudlobby.paths import load_lib_module
        reader = load_lib_module(_paths.lib, "plane-readers.py")
        own_id = reader.fleet_events(conn, F, event_type="service_down")[0]["_event_id"]
    result = show(own_id)
    assert result.returncode == 0 and json.loads(result.stdout)["data"]["event"] == {
        "event_id": own_id, "fleet": F, "occurred_at": own["ts"], "bot": "alpha",
        "type": "service_down", "source": "pulse", "severity": "critical",
        "data": own["data"], "detail_truncated": False, "match": None}
    denied = show(foreign)
    assert denied.returncode == 3 and json.loads(denied.stdout)["error"]["code"] == "not_found"


def test_event_list_refuses_newer_plane_schema(scene, monkeypatch):
    from types import SimpleNamespace
    from claudlobby import context
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands import events
    from claudlobby.plane.migrations import SCHEMA_USER_VERSION

    root, paths = scene
    with sqlite3.connect(root / "state/plane/plane.db") as conn:
        conn.execute(f"PRAGMA user_version={SCHEMA_USER_VERSION + 1}")
    monkeypatch.setattr(context, "resolve_paths", lambda **_: paths)
    args = SimpleNamespace(seed=False, event_action="list", limit=10, since=None,
                           root=root, fleet=F, bot=None, type=None, source=None,
                           critical=False, cursor=None)
    with pytest.raises(CommandFailure) as failure:
        events.dispatch(args)
    assert failure.value.error.code == "downgrade"


_ABOUT = ("--bot finds the events recorded for the bot and those that list it by name,"
          " not a name that stands only in an event's text.")
_NO_SUCH_BOT = "No bot of that name in this fleet."


def _said(root, *args) -> list[str]:
    """The lines `event list` prints, without the closing coverage line."""
    result = _events_cmd(root, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.rstrip("\n").splitlines()
    assert lines[-1].startswith("coverage:"), lines
    return lines[:-1]


@pytest.mark.parametrize("args, looked, more", [
    ((), "no --since", []),
    (("--type", "bot_hold"), "--type bot_hold; no --since", []),
    (("--source", "nobody", "--critical", "--since", "2099-01-01T00:00:00Z"),
     "--source nobody; --critical; --since 2099-01-01T00:00:00Z", []),
    (("--type", ""), "--type ; no --since", []),
    (("--bot", "w1", "--type", "bot_hold"), "--bot w1; --type bot_hold; no --since", [_ABOUT]),
    (("--bot", "W1", "--type", "bot_hold"), "--bot W1; --type bot_hold; no --since", [_ABOUT]),
    (("--bot", "w9"), "--bot w9; no --since", [_ABOUT, _NO_SUCH_BOT]),
    (("--bot", "fleet"), "--bot fleet; no --since", []),
])
def test_an_empty_event_list_says_what_it_looked_at(tmp_path, args, looked, more):
    root, _paths, _, _ = _scene(tmp_path)
    initialize_plane(root)

    assert _said(root, *args) == ["No events found.", f"Looked at: fleet {F}; {looked}.", *more]


def test_an_answer_with_events_prints_no_looked_at_line(scene):
    root, _paths = scene

    said = _said(root)

    assert len(said) == 4 and not any(line.startswith(("Looked at:", "--bot")) for line in said)


def test_a_manifest_that_cannot_be_read_makes_no_claim_about_the_bot(tmp_path):
    root, paths, _, _ = _scene(tmp_path)
    initialize_plane(root)
    paths.fleet_yaml.write_text("fleet: [unclosed\n")

    assert _said(root, "--bot", "w9") == [
        "No events found.", f"Looked at: fleet {F}; --bot w9; no --since.", _ABOUT]


def test_every_json_answer_names_the_fleet_and_the_filters(scene):
    root, _paths = scene
    none_asked = {"bot": None, "type": None, "source": None, "critical": False, "since": None}

    full = json.loads(_events_cmd(root, "--json").stdout)["data"]
    empty = json.loads(_events_cmd(root, "--json", "--bot", "w9", "--type", "bot_hold",
                                   "--source", "pulse", "--critical", "--since", "24h").stdout)["data"]

    assert full["items"] and full["fleet"] == F and full["filters"] == none_asked
    assert empty["items"] == [] and empty["fleet"] == F
    assert empty["filters"] == {"bot": "w9", "type": "bot_hold", "source": "pulse",
                                "critical": True, "since": "24h"}


def _shown_event(monkeypatch, capsys, root, event_id):
    """The lines `event show` prints for a person, with times read in New York and this test's home folder."""
    from zoneinfo import ZoneInfo

    from claudlobby import context
    from claudlobby.__main__ import main

    package = source_package()
    monkeypatch.setattr(context, "get_resources", lambda: package)
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: ZoneInfo("America/New_York"))
    monkeypatch.setenv("HOME", str(root / "user-home"))
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "BOT_ID", "BOT_NAME", "BOT_DIR", "FLEET_ROOT"):
        monkeypatch.delenv(key, raising=False)
    capsys.readouterr()
    assert main(["--root", str(root), "--fleet", F, "event", "show", event_id]) == 0
    return capsys.readouterr().out.splitlines()


def test_event_show_says_when_from_where_and_the_detail_a_field_a_line(tmp_path, monkeypatch, capsys):
    root, _, _, _ = _scene(tmp_path)
    reason = "the build did not finish " + "and on " * 40 + "until the end"
    event_id = _land(root, "alpha", "made_up_later", "2026-06-10T10:00:00-04:00",
                     {"attempts": 3, "job": "weekly-page", "reason": reason, "steps": ["fetch", "build"],
                      "limits": {"a": 1, "b": 2}, "codes": [1, 2], "retried": True, "empty": ""},
                     source="nightly-job")

    assert _shown_event(monkeypatch, capsys, root, event_id) == [
        f"{event_id}\tmade_up_later\talpha\t2026-06-10T14:00:00Z",
        "when\t2026-06-10 10:00 EDT",
        "source\tnightly-job",
        f'reason="{reason}"',
        "job=weekly-page",
        "retried=true",
        'steps="fetch, build"',
        "attempts=3",
        "limits={2 keys}",
        "codes=[2 items]",
    ]


def test_event_show_masks_and_flattens_a_detail_as_the_list_does(tmp_path, monkeypatch, capsys):
    root, _, _, _ = _scene(tmp_path)
    token = "ghp_" + "x" * 36
    event_id = _land(root, "alpha", "made_up_later", "2026-06-10T10:00:00-04:00",
                     {"path": f"{root}/user-home/notes.txt", "api_token": "abc123", "note": f"used {token} once",
                      "said": "first line\nsecond\tline\u001b[2J\u202eend"}, source="nightly\njob")

    lines = _shown_event(monkeypatch, capsys, root, event_id)

    assert lines[2] == "source\tnightly job"
    assert sorted(lines[3:]) == [
        "api_token=[redacted]", 'note="used [redacted] once"', "path=~/notes.txt",
        'said="first line second line[2Jend"']
    assert token not in "\n".join(lines) and "abc123" not in "\n".join(lines)


def test_event_show_says_when_there_is_no_detail_and_when_it_was_cut(tmp_path, monkeypatch, capsys):
    root, _, _, _ = _scene(tmp_path)
    bare = _land(root, "fleet", "made_up_later", "2026-06-10T10:00:00-04:00")
    cut = _land(root, "alpha", "made_up_later", "2026-06-10T10:05:00-04:00", {"message": "x" * 20_000})

    assert _shown_event(monkeypatch, capsys, root, bare)[2:] == ["source\tpulse", "no detail"]
    assert _shown_event(monkeypatch, capsys, root, cut)[1:] == [
        "when\t2026-06-10 10:05 EDT", "source\tplane", "(truncated)"]


def test_event_show_prints_the_json_and_exit_statuses_it_did(tmp_path):
    root, _, _, _ = _scene(tmp_path)
    event_id = _land(root, "alpha", "made_up_later", "2026-06-10T10:00:00-04:00",
                     {"path": f"{root}/user-home/notes.txt", "said": "a\nb"})

    def show(which):
        return subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(root), "--fleet", F, "--json",
                               "event", "show", which], capture_output=True, text=True, timeout=180,
                              env=plane_env(root))

    found = show(event_id)
    result = json.loads(found.stdout)
    assert found.returncode == 0
    assert found.stdout == json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n"
    assert result["data"] == {"event": {
        "event_id": event_id, "fleet": F, "occurred_at": "2026-06-10T14:00:00Z", "bot": "alpha",
        "type": "made_up_later", "source": "pulse", "severity": None, "detail_truncated": False, "match": None,
        "data": {"path": f"{root}/user-home/notes.txt", "said": "a\nb"}}}
    missing = show("ev_" + "0" * 32)
    assert (missing.returncode, json.loads(missing.stdout)["error"]["code"]) == (3, "not_found")
