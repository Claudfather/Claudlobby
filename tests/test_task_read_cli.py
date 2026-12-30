"""Public canonical reads from a selected private activation and real SQLite."""

import base64
import builtins
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from claudlobby import context
from claudlobby.__main__ import main
from claudlobby.plane.db import db_file
from claudlobby.plane.time import SINCE_FORMS
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.plane_fixtures import with_messages
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_state import _assignment, _event, _task


@pytest.fixture
def active(cold, monkeypatch):  # noqa: F811 — pytest fixture parameter
    root, _, _, host = cold
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "BOT_ID", "BOT_NAME", "BOT_DIR", "FLEET_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(context, "get_resources", lambda: host.package)
    return root, host


def _call(capsys, root, *argv, expected=0):
    assert main(["--root", str(root), "--json", *argv]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == 1 and result["ok"] is (expected == 0)
    assert result["request_id"] is None
    return result


def test_finished_since_a_moment_lists_the_newest_end_first_with_its_words(active, capsys):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    with sqlite3.connect(db_file(root)) as conn:
        for name, day in (("old", 1), ("first", 11), ("second", 12)):
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
            _event(conn, f"wi_{name}", f"asg_{name}", "completed", fleet_uid=fleet_uid, actor_uid=worker,
                   detail=json.dumps({"summary": f"The {name}\none."}))
            conn.execute("UPDATE assignments SET assignee_uid=? WHERE work_item_id=?",
                         (worker, f"wi_{name}"))
            conn.execute("UPDATE events SET occurred_at=? WHERE work_item_id=?", (f"2026-09-{day:02}T08:00:00+00:00", f"wi_{name}"))
    listing = ("task", "list", "--state", "completed", "--since", "2026-09-11T00:00:00+02:00")
    data = _call(capsys, root, *listing)["data"]
    assert [(row["task_id"], row["summary"], row["finished_by_uid"]) for row in data["items"]] == [
        ("wi_second", "The second\none.", worker), ("wi_first", "The first\none.", worker)]
    assert (data["next_cursor"], data["unread"]) == (None, [])
    assert len(_call(capsys, root, *listing, "--bot", "worker")["data"]["items"]) == 2
    assert _call(capsys, root, *listing, "--bot", bindings["manager"])["data"]["items"] == []
    page = _call(capsys, root, *listing, "--limit", "1")["data"]
    rest = _call(capsys, root, *listing, "--limit", "1", "--cursor", page["next_cursor"])["data"]
    assert [row["task_id"] for row in rest["items"]] == ["wi_first"] and rest["next_cursor"] is None
    assert main(["--root", str(root), *listing]) == 0
    assert capsys.readouterr().out.splitlines()[0].endswith("\tKeep my title\tThe second one.")
    for refused in (("--state", "completed", "--since", "2026-09-11"), ("--since", "2026-09-11T00:00:00Z"),
                    ("--state", "completed", "--since", "2026-09-11T00:00:00Z", "--limit", "51")):
        error = _call(capsys, root, "task", "list", *refused, expected=2)["error"]
        assert error["code"] == "invalid_argument" and any(word in error["message"] for word in ("zone", "states", "50"))


def test_a_since_counted_back_from_now_lists_what_ended_in_it_and_its_pages_keep_the_moment(active, capsys):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    now = datetime.now(timezone.utc)
    with sqlite3.connect(db_file(root)) as conn:
        for name, hours in (("hours", 2), ("days", 72), ("older", 240)):
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
            _event(conn, f"wi_{name}", f"asg_{name}", "completed", fleet_uid=fleet_uid, actor_uid=worker)
            conn.execute("UPDATE events SET occurred_at=? WHERE work_item_id=?",
                         ((now - timedelta(hours=hours)).isoformat(), f"wi_{name}"))
    listing = ("task", "list", "--state", "completed", "--since")

    def listed(since, *more):
        data = _call(capsys, root, *listing, since, *more)["data"]
        return [row["task_id"] for row in data["items"]], data

    assert [listed(back)[0] for back in ("90m", "3h", "7d", "30d")] == [
        [], ["wi_hours"], ["wi_hours", "wi_days"], ["wi_hours", "wi_days", "wi_older"]]
    first_ids, first = listed("7d", "--limit", "1")
    rest_ids, rest = listed("7d", "--limit", "1", "--cursor", first["next_cursor"])
    assert (first_ids, rest_ids, rest["next_cursor"]) == (["wi_hours"], ["wi_days"], None)
    assert rest["since"] == first["since"]  # read back from the cursor, not counted again
    moment = datetime.fromisoformat(first["since"].replace("Z", "+00:00"))
    assert now - timedelta(days=7) <= moment <= now - timedelta(days=7) + timedelta(minutes=5)
    for other in ("8d", first["since"]):
        error = _call(capsys, root, *listing, other, "--limit", "1", "--cursor", first["next_cursor"],
                      expected=2)["error"]
        assert error["code"] == "invalid_argument", other
    # A time with its zone makes the cursor it made before, so one made before goes on working.
    cursor = listed("2026-01-01T00:00:00Z", "--limit", "1")[1]["next_cursor"]
    assert set(json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))) == {
        "v", "query", "fleet_uid", "state", "since", "bot_uid", "limit", "after"}


def test_a_since_that_names_no_time_is_refused_without_saying_it_back(active, capsys):
    root, _ = active
    for typed in (("--since", "0d"), ("--since", "-1d"), ("--since=-1d",), ("--since", "1w"),
                  ("--since", "yesterday"), ("--since", "2026-09-11")):
        for state in ((), ("--state", "completed")):
            error = _call(capsys, root, "task", "list", *state, *typed, expected=2)["error"]
            assert (error["code"], error["message"]) == ("invalid_argument", SINCE_FORMS), (state, typed)
    # A time back from now takes a state that ends, as a time does.
    assert "states" in _call(capsys, root, "task", "list", "--since", "7d", expected=2)["error"]["message"]
    assert main(["--root", str(root), "task", "list", "--state", "completed", "--since", "30m"]) == 0
    assert capsys.readouterr().out == "No task in fleet example matches --state completed --since 30m.\n"


@pytest.mark.parametrize("command, also, recorded", [
    (("list", "--state", "all"), "", ()),
    (("list", "--state", "completed", "--since", "2026-09-11T00:00:00Z"), "\tAll\\u001b[2J done. Twice.\n", ("summary",)),
    (("show", "wi_odd"), "\nhttps://example.invalid/\\u001b[2J1\tunknown\n", ("pr_url",))])
def test_what_people_and_bots_wrote_is_shown_with_its_control_characters_written_out(active, capsys, command, also, recorded):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    wrote = {"summary": "All\x1b[2J done.\nTwice.", "pr_url": "https://example.invalid/\x1b[2J1"}
    title = "Paint\x1b[2J\nthe \u202edoor"
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_odd", fleet_uid=fleet_uid)
        _assignment(conn, "asg_odd", "wi_odd", fleet_uid=fleet_uid)
        _event(conn, "wi_odd", "asg_odd", "completed", fleet_uid=fleet_uid, actor_uid=worker,
               detail=json.dumps(wrote))
        conn.execute("UPDATE assignments SET assignee_uid=?", (worker,))
        conn.execute("UPDATE work_items SET title=?", (title,))
        conn.execute("UPDATE events SET occurred_at='2026-09-12T08:00:00+00:00', source_ref='report:odd'")
    assert main(["--root", str(root), "task", *command]) == 0
    plain = capsys.readouterr().out
    assert "\tPaint\\u001b[2J\\nthe \\u202edoor" in plain and also in plain and "\x1b" not in plain
    data = json.dumps(_call(capsys, root, "task", *command)["data"])
    assert all(json.dumps(text) in data for text in (title, *(wrote[key] for key in recorded)))


def test_list_show_assignment_and_scoped_reference_hints_are_read_only(active, capsys):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_first", fleet_uid=bindings["fleet_uid"], source_ref="dispatch-log:old-17")
        _task(conn, "wi_second", fleet_uid=bindings["fleet_uid"])
        conn.execute("UPDATE work_items SET project_key=NULL, workstream_id=NULL "
                     "WHERE fleet_uid=?", (bindings["fleet_uid"],))
        _assignment(conn, "asg_first", "wi_first", fleet_uid=bindings["fleet_uid"])
        conn.execute("UPDATE assignments SET assignee_uid=? WHERE assignment_id='asg_first'",
                     (bindings["bots"]["worker"],))
    with sqlite3.connect(db_file(root)) as conn:
        before = (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                  conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])

    first_result = _call(capsys, root, "task", "list", "--limit", "1")
    assert first_result["release_id"] == None
    first = first_result["data"]
    assert [item["task_id"] for item in first["items"]] == ["wi_first"]
    assert first["next_cursor"]
    second = _call(capsys, root, "task", "list", "--limit", "1", "--cursor",
                   first["next_cursor"])["data"]
    assert [item["task_id"] for item in second["items"]] == ["wi_second"]
    assert second["next_cursor"] is None
    filtered = _call(capsys, root, "task", "list", "--bot", "worker")["data"]
    assert [item["task_id"] for item in filtered["items"]] == ["wi_first"]
    shown = _call(capsys, root, "task", "show", "wi_first")["data"]["task"]
    assert shown["display_ids"] == ["old-17"]
    assignment = _call(capsys, root, "assignment", "show", "asg_first")["data"]
    assert assignment["assignment"]["task_id"] == shown["task_id"]
    assert assignment["delivery"] is None and assignment["instructions_state"] == "none"
    assert main(["--root", str(root), "assignment", "show", "asg_first"]) == 0
    assert "instructions_state\tnone" in capsys.readouterr().out.splitlines()
    wrong = _call(capsys, root, "task", "show", "asg_first", expected=4)["error"]
    assert wrong["code"] == "wrong_reference"
    assert wrong["hint"]["next_command"] == ["task", "show", "wi_first"]
    assert main(["--root", str(root), "task", "show", "asg_first"]) == 4
    plain = capsys.readouterr()
    assert "inspect claudlobby task show wi_first" in plain.err
    assert "ReferenceHint(" not in plain.err and "{'candidates'" not in plain.err
    legacy = _call(capsys, root, "task", "show", "old-17", expected=4)["error"]
    assert legacy["hint"]["total_matches"] == 1
    missing = _call(capsys, root, "task", "show", "wi_foreign", expected=3)["error"]
    assert missing["code"] == "not_found"
    if missing["hint"] is not None:
        assert missing["hint"]["candidates"] == []
    _call(capsys, root, "task", "list", "--limit", "2", "--cursor",
          first["next_cursor"], expected=2)
    outside = _call(capsys, root, "task", "list", "--bot", "outside", expected=3)
    assert shlex.split(outside["error"]["hint"]) == [
        "inspect", "claudlobby", "--root", str(root.resolve()), "--fleet", "example", "bot", "list"]
    with sqlite3.connect(db_file(root)) as conn:
        after = (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                 conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])
    assert after == before


def test_empty_or_absent_plane_and_invalid_generated_origin_never_initialize(active, monkeypatch, capsys):
    root, _ = active
    assert _call(capsys, root, "task", "list")["data"]["items"] == []
    assert _call(capsys, root, "--seed", "task", "list", expected=4)["error"]["code"] == "conflict"
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv("BOT_ID", "")
    error = _call(capsys, root, "task", "list", expected=2)["error"]
    assert error["code"] == "invalid_argument"
    monkeypatch.delenv("BOT_ID")
    monkeypatch.delenv("FLEET_NAME")
    db_file(root).rename(root / "plane-db-offline")
    assert _call(capsys, root, "task", "list", expected=6)["error"]["code"] == "unavailable"
    assert not db_file(root).exists()


def test_task_reviews_reads_host_evidence_without_writing_and_refuses_plane_outage(active, monkeypatch, capsys):
    root, host = active
    from claudlobby import review_queries, review_rules
    from claudlobby.plane.emit_api import emit_batch

    url = "https://github.com/org/repo/pull/1046"
    ts = "2026-09-02T14:00:00Z"
    doc = Path(__file__).resolve().parents[1] / "library/expertise/code-review.md"
    # The header as a reviewer posts it: the doc quotes it in backticks inside a
    # bullet, and a header inside a bullet is prose to the header-only reader (#2029).
    posted = [match.group(1) if (match := re.search(r"`(\*\*[^`]*)`", line)) else line.strip()
              for line in doc.read_text().splitlines() if "<" not in line]
    examples = [line for line in posted if review_rules.parse_verdict(line) == review_rules.APPROVE]
    assert examples, "the documented approve header must reach the public review reader"
    doc_header = examples[0]
    anchor = review_rules.parse_anchor(doc_header)
    assert anchor and review_rules.parse_header_identity(doc_header) == "alex"
    doc_head = anchor + "0" * (40 - len(anchor))
    emit_batch(root, with_messages([
        {"event_type": "system", "emitter": "report-back", "fleet": "other",
         "source_ref": f"report-back:msg_{'8':0>32}", "occurred_at": ts,
         "payload": {"event": "report_status", "subject_kind": "actor",
                     "subject": "bot:other/worker",
                     "data": {"status": "completed", "pr_url": url,
                              "pr_role": "reviewed"}}},
        {"event_type": "system", "emitter": "report-back", "fleet": "example",
         "source_ref": f"report-back:msg_{'9':0>32}", "occurred_at": ts,
         "payload": {"event": "report_status", "subject_kind": "actor",
                     "subject": "bot:example/worker",
                     "data": {"status": "completed", "pr_url": url,
                              "pr_role": "authored"}}},
        {"event_type": "system", "emitter": "report-back", "fleet": "other",
         "source_ref": f"report-back:msg_{'a':0>32}", "occurred_at": "2026-09-27T00:00:08Z",
         "payload": {"event": "report_status", "subject_kind": "actor",
                     "subject": "bot:other/alex",
                     "data": {"status": "completed",
                              "pr_url": "https://github.com/org/repo/pull/1913",
                              "pr_role": "reviewed"}}},
    ]))
    head = "b27ffc2c16e9dc3972332a550925b33f1b6143b1"
    payload = {"number": 1046, "title": "Review", "headRefOid": head,
               "reviews": [{"submittedAt": "2026-09-02T13:59:52Z",
                            "body": "**[worker] [VERDICT] request-changes** reviewed against b27ffc2"}],
               "comments": []}
    doc_payload = {"number": 1913, "title": "Doc-sourced fixture", "headRefOid": doc_head,
                   "reviews": [{"submittedAt": "2026-09-27T00:00:00Z", "body": doc_header}],
                   "comments": []}

    def github(args):
        assert args[0:2] == ["pr", "view"]
        assert args[3:] == ["--repo", "org/repo", "--json",
                            review_queries.PR_READ_FIELDS]
        return {"1046": payload, "1913": doc_payload}[args[2]]

    monkeypatch.setattr(review_queries, "_gh", github)
    with sqlite3.connect(db_file(root)) as conn:
        before = (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                  conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])
    result = _call(capsys, root, "task", "reviews", "org/repo", "--pr", "1046")
    data = result["data"]
    assert result["release_id"] == None
    assert data["caller_fleet"] == "example" and data["host_scope"] == "all fleets in the selected root"
    assert data["rows"] == 2 and data["fleets"] == ["other"]
    assert data["attribution_events"][0]["events"][0]["actor"] == "bot:other/worker"
    assert data["prs"][0]["blocking"] and data["merge_authorization"] is False
    doc_result = _call(capsys, root, "task", "reviews", "org/repo", "--pr", "1913")["data"]
    assessed = doc_result["prs"][0]
    assert assessed["resolved"]["bot:other/alex"]["verdict"] == review_rules.APPROVE
    assert assessed["resolved"]["bot:other/alex"]["anchor"] == anchor
    assert assessed["blocking"] == assessed["stale"] == assessed["unanchored"] == []
    assert doc_result["attribution_events"][0]["events"][0]["actor"] == "bot:other/alex"
    with sqlite3.connect(db_file(root)) as conn:
        after = (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                 conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])
    assert after == before
    with sqlite3.connect(db_file(root)) as conn:
        changed = conn.execute(
            "UPDATE registry_snapshots SET host_uid=?"
            " WHERE entity_type='fleet' AND entity_alias='example'",
            ("host_" + "f" * 32,))
        assert changed.rowcount == 1
    mismatch = _call(capsys, root, "task", "reviews", "org/repo", "--pr", "1046",
                     expected=4)["error"]
    assert mismatch["code"] == "conflict" and "host" in mismatch["message"]
    with sqlite3.connect(db_file(root)) as conn:
        conn.execute("UPDATE registry_snapshots SET host_uid=?"
                     " WHERE entity_type='fleet' AND entity_alias='example'",
                     (data["host_uid"],))
        conn.execute("UPDATE registry_snapshots SET entity_alias='other'"
                     " WHERE entity_type='fleet' AND entity_alias='example'")
    mismatch = _call(capsys, root, "task", "reviews", "org/repo", "--pr", "1046",
                     expected=4)["error"]
    assert mismatch["code"] == "conflict"
    with sqlite3.connect(db_file(root)) as conn:
        conn.execute("UPDATE registry_snapshots SET entity_alias='example'"
                     " WHERE entity_type='fleet' AND entity_alias='other'")
    db_file(root).rename(root / "plane-db-offline")
    assert _call(capsys, root, "task", "reviews", "org/repo", "--pr", "1046",
                 expected=6)["error"]["code"] == "unavailable"
    assert not db_file(root).exists()


def test_task_reviews_matches_recorded_verdict_url_with_mixed_case_repo(active, monkeypatch, capsys):
    from claudlobby import review_queries
    from tests.test_who_reviewed import LPR, _gh_review, _payload, _review_url, _reviewed, _verdict

    root, _ = active
    ts = "2000-01-01T12:00:00Z"
    url = _review_url(1)
    _reviewed(root, "worker", ts, url, fleet="example")
    payload = _payload(reviews=[_gh_review(ts, _verdict("worker"), "review-node")])
    monkeypatch.setattr(review_queries, "_gh", lambda args: payload)
    monkeypatch.setattr(review_queries, "fetch_review_urls", lambda repo, number: {"review-node": url})

    data = _call(capsys, root, "task", "reviews", "OrG/RePo", "--pr", str(LPR))["data"]
    attribution, = data["attribution_events"]
    event, = attribution["events"]
    assert attribution["review_urls"]["state"] == "read"
    assert (event["verdict"], event["method"], event["actor"]) == ("MATCH", "url", "bot:example/worker")
    assert data["prs"][0]["blocking"] == []


def test_help_and_syntax_remain_dependency_light(monkeypatch, capsys):
    original = builtins.__import__

    def reject(name, *args, **kwargs):
        if name.split(".")[0] in {"yaml", "jinja2", "pydantic"} or name.endswith(".task_read"):
            raise ImportError("blocked task read dependency")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", reject)
        with pytest.raises(SystemExit) as exited:
            main(["task", "list", "--help"])
        assert exited.value.code == 0
        assert "--cursor" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        main(["--json", "assignment", "show", "--bad=private-value"])
    output = capsys.readouterr().out
    assert exited.value.code == 2 and "private-value" not in output
    assert json.loads(output)["command"] == "assignment.show"


def _use_git_current(active, monkeypatch):
    """Reuse the existing private Plane with an honestly committed Git snapshot."""
    root, host = active
    monkeypatch.setattr(context, "get_resources", lambda: host.package)
    monkeypatch.delenv("CLAUDLOBBY_RELEASE_ID", raising=False)
    (root / "state/selected-release.json").write_text("historical broken pointer\n")
    from claudlobby.active_config import read_current_config
    return root, host.package, read_current_config(root,
        installation=host.package.installation, revision=host.package.source_revision)


def test_git_task_read_uses_current_snapshot_and_retains_query_cursor_contract(active, monkeypatch, capsys):
    from claudlobby.activation_identity import read_current_identity_bindings
    root, package, snapshot = _use_git_current(active, monkeypatch)
    bindings = read_current_identity_bindings(root, "example", package=package)
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_git_one", fleet_uid=bindings["fleet_uid"])
        _task(conn, "wi_git_two", fleet_uid=bindings["fleet_uid"])
    first = _call(capsys, root, "task", "list", "--limit", "1")
    assert first["release_id"] is None
    assert first["data"]["source_revision"] == package.source_revision
    assert first["data"]["config_fingerprint"] == snapshot["fingerprint"]
    second = _call(capsys, root, "task", "list", "--limit", "1", "--cursor", first["data"]["next_cursor"])
    assert [item["task_id"] for item in second["data"]["items"]] == ["wi_git_two"]


def test_git_task_read_refuses_configuration_change_during_query(active, monkeypatch, capsys):
    from claudlobby import active_config, task_queries
    root, package, snapshot = _use_git_current(active, monkeypatch)
    query = task_queries.list_tasks
    def changed(*args, **kwargs):
        page = query(*args, **kwargs)
        following = json.loads(json.dumps(snapshot))
        following["fleets"]["example"]["fleet"] += "\n# changed during read\n"
        following["fingerprint"] = active_config._fingerprint(following)
        active_config.publish_current_config(following, installation=package.installation,
                                             expected_previous=snapshot["fingerprint"])
        return page
    monkeypatch.setattr(task_queries, "list_tasks", changed)
    result = _call(capsys, root, "task", "list", expected=4)
    assert result["error"]["retryable"] is True
    assert "items" not in result["data"]


TASK_HEX = "wi_" + "c0ffee11" + "0" * 24  # a prefix read needs wi_ and 8 hex digits


def _event_plane(root, host):
    """wi_main: asg_a (accepted, progress, one event under wi_other's task_id, closed by a
    task-level cancelled ingested after its row), asg_b (closed by its own event), asg_c (no
    events of its own; the cancel closes it too); a task-level event with no assignment.
    wi_two: two open assignments. wi_one: one current assignment. TASK_HEX, which a prefix can
    name: one current assignment (asg_hex) with one event."""
    from claudlobby.activation_identity import read_current_identity_bindings
    fleet = read_current_identity_bindings(root, "example", package=host.package)["fleet_uid"]
    with sqlite3.connect(db_file(root)) as conn:
        for tid in ("wi_main", "wi_other", "wi_two", "wi_one", TASK_HEX):
            _task(conn, tid, fleet_uid=fleet)
        for aid, tid in (("asg_a", "wi_main"), ("asg_b", "wi_main"), ("asg_c", "wi_main"),
                         ("asg_t1", "wi_two"), ("asg_t2", "wi_two"), ("asg_one", "wi_one"),
                         ("asg_hex", TASK_HEX)):
            _assignment(conn, aid, tid, fleet_uid=fleet)
        for tid, aid, name in (("wi_main", "asg_a", "accepted"), ("wi_main", "asg_a", "progress"),
                               ("wi_other", "asg_a", "progress"), ("wi_main", "asg_b", "returned_blocked"),
                               ("wi_main", None, "nudged"), ("wi_main", None, "cancelled"),
                               (TASK_HEX, "asg_hex", "accepted")):
            _event(conn, tid, aid, name, fleet_uid=fleet)
    return fleet


def test_assignment_show_prints_each_event_once_and_keeps_every_fact(active, capsys):
    root, host = active
    fleet = _event_plane(root, host)
    from claudlobby.task_queries import show_assignment
    shown = {}
    with sqlite3.connect(db_file(root)) as conn:
        for aid in ("asg_a", "asg_b", "asg_c", "asg_t1", "asg_t2", "asg_one"):
            # The printed text, not `_call`'s parse: only the text shows an event printed twice.
            assert main(["--root", str(root), "--json", "assignment", "show", aid]) == 0
            out = capsys.readouterr().out
            data = shown[aid] = json.loads(out)["data"]
            events = data["events"]
            ids = [e["event_id"] for e in events]
            assert [e["ingest_seq"] for e in events] == sorted(e["ingest_seq"] for e in events)
            named = [i["event_id"] for i in data["task"]["issues"]]  # an issue names its event; not a TaskEvent
            for event_id in ids:
                assert out.count(f'"event_id":"{event_id}"') == 1 + named.count(event_id)
            # Every value of main's output, from the same reducer views, is still reachable.
            view = show_assignment(conn, aid, fleet_uid=fleet)
            old_a, old_t = json.loads(json.dumps(asdict(view.assignment))), json.loads(json.dumps(asdict(view.task)))
            by_id = {e["event_id"]: e for e in events}
            assert old_a["history"] == [e for e in events if e["assignment_id"] == aid]
            assert old_t["history"] == [e for e in events if e["task_id"] == old_t["task_id"]]
            new_t = data["task"]
            for old, new in [(old_a, data["assignment"]), *zip(old_t["assignments"], new_t["assignments"])]:
                assert old["terminal_event"] == (by_id[new["terminal_event_id"]] if new["terminal_event_id"] else None)
                assert {k: v for k, v in old.items() if k not in ("history", "terminal_event")} == {
                    k: v for k, v in new.items() if k != "terminal_event_id"}
            closing = new_t["terminal_event_id"]
            assert old_t["terminal_event"] == (by_id[closing] if closing else None)
            assert (old_t["current_assignment"] or {}).get("assignment_id") == new_t["current_assignment_id"]
            nested = ("history", "terminal_event", "current_assignment", "assignments")
            added = ("terminal_event_id", "current_assignment_id", "assignments")
            assert ({k: v for k, v in old_t.items() if k not in nested}
                    == {k: v for k, v in new_t.items() if k not in added})
    a, b = shown["asg_a"], shown["asg_b"]
    # One ledger for the task, whichever of its assignments is shown.
    assert len(a["events"]) == len(b["events"]) == len(shown["asg_c"]["events"]) == 6
    assert any(e["task_id"] == "wi_other" for e in a["events"])
    assert a["assignment"]["terminal_event_id"] == a["task"]["terminal_event_id"] is not None
    cancel = next(e for e in a["events"] if e["event_id"] == a["task"]["terminal_event_id"])
    assert cancel["assignment_id"] is None
    assert b["assignment"]["terminal_event_id"] not in (None, b["task"]["terminal_event_id"])
    one = shown["asg_one"]
    assert one["task"]["current_assignment_id"] == "asg_one" and one["assignment"]["terminal_event_id"] is None
    for two in (shown["asg_t1"], shown["asg_t2"]):
        assert two["task"]["current_assignment_id"] is None
        assert [i["code"] for i in two["task"]["issues"] if i["blocking"]] == ["multiple_current_assignments"]
        assert [x["terminal_event_id"] for x in two["task"]["assignments"]] == [None, None]


def _old_task_show(data):
    """Main's `data["task"]` of `task show`, rebuilt from this head's `data["task"]` and
    `data["events"]` with #2768's derivations and nothing else. Lists keep their order."""
    events = data["events"]
    by_id = {e["event_id"]: e for e in events}

    def with_events(record, key, own):
        old = {k: v for k, v in record.items() if k != "terminal_event_id"}
        old["history"] = [e for e in events if e[key] == own]
        closing = record["terminal_event_id"]
        old["terminal_event"] = by_id[closing] if closing else None
        return old

    task = data["task"]
    assignments = [with_events(a, "assignment_id", a["assignment_id"]) for a in task["assignments"]]
    old = with_events({k: v for k, v in task.items() if k not in ("assignments", "current_assignment_id")},
                      "task_id", task["task_id"])
    old["assignments"] = assignments
    current = task["current_assignment_id"]
    old["current_assignment"] = (next(a for a in assignments if a["assignment_id"] == current)
                                 if current else None)
    return old


def test_task_show_prints_each_event_once_and_keeps_every_fact(active, capsys):
    root, host = active
    fleet = _event_plane(root, host)
    from claudlobby.task_queries import show_task
    listed = _call(capsys, root, "task", "list", "--state", "all")["data"]  # task list's envelope
    shown = {}
    with sqlite3.connect(db_file(root)) as conn:
        for tid in ("wi_main", "wi_other", "wi_two", "wi_one", TASK_HEX):
            # The printed text, not `_call`'s parse: only the text shows an event printed twice.
            assert main(["--root", str(root), "--json", "task", "show", tid]) == 0
            out = capsys.readouterr().out
            data = shown[tid] = json.loads(out)["data"]
            assert "events" in data and "history" not in data["task"]
            events = data["events"]
            keys = [(e["ingest_seq"], e["event_id"]) for e in events]
            assert keys == sorted(keys) and len(set(keys)) == len(keys)
            named = [i["event_id"] for i in data["task"]["issues"]]  # an issue names its event; not a TaskEvent
            for _, event_id in keys:
                assert out.count(f'"event_id":"{event_id}"') == 1 + named.count(event_id)
            # Main's whole data["task"], lists in order, from the new task and events alone.
            old = json.loads(json.dumps(asdict(show_task(conn, tid, fleet_uid=fleet))))
            assert _old_task_show(data) == old
            assert old["history"] == [e for e in events if e["task_id"] == tid]
            assert data["pull_requests"] == []
            # Fleet, manager and provenance still agree with the list.
            assert ({k: v for k, v in data.items() if k not in ("task", "events", "pull_requests")}
                    == {k: v for k, v in listed.items() if k not in ("bot", "items", "events", "next_cursor", "issues")})
    wi_main, other, two, one = (shown[t]["task"] for t in ("wi_main", "wi_other", "wi_two", "wi_one"))
    main_events = shown["wi_main"]["events"]
    assert len(main_events) == 6 and wi_main["state"] == "cancelled" and wi_main["current_assignment_id"] is None
    closers = {a["assignment_id"]: a["terminal_event_id"] for a in wi_main["assignments"]}
    # The task-level cancel closes asg_a and asg_c, whose histories do not hold it; asg_b closed itself.
    assert closers["asg_a"] == closers["asg_c"] == wi_main["terminal_event_id"] is not None
    assert closers["asg_b"] not in (None, closers["asg_a"])
    assert any(e["task_id"] == "wi_other" and e["assignment_id"] == "asg_a" for e in main_events)
    # wi_other has no assignment of its own; its one event names wi_main's asg_a.
    assert other["assignments"] == [] and other["terminal_event_id"] is None and other["state"] == "queued"
    assert [(e["task_id"], e["assignment_id"]) for e in shown["wi_other"]["events"]] == [("wi_other", "asg_a")]
    assert [i["code"] for i in other["issues"]] == ["mismatched_task_event"]
    assert one["current_assignment_id"] == "asg_one" and one["state"] == "assigned"
    assert two["current_assignment_id"] is None and two["state"] is None
    assert [i["code"] for i in two["issues"] if i["blocking"]] == ["multiple_current_assignments"]
    assert [a["terminal_event_id"] for a in two["assignments"]] == [None, None]
    # The same task in the same shape from either door.
    asg = _call(capsys, root, "assignment", "show", "asg_a")["data"]
    assert asg["task"] == wi_main and asg["events"] == main_events
    # A prefix read adds resolved_from_prefix and nothing else.
    prefixed = _call(capsys, root, "task", "show", "wi_c0ffee11")["data"]
    assert prefixed["resolved_from_prefix"] == {"prefix": "wi_c0ffee11", "id": TASK_HEX}
    assert {k: v for k, v in prefixed.items() if k != "resolved_from_prefix"} == shown[TASK_HEX]
    assert shown[TASK_HEX]["task"]["current_assignment_id"] == "asg_hex"


_PULL = "https://github.com/example/repo/pull/"


def _report_prs(root, reports, ended=()):
    """Record a report for each (task, assignment, pull request) of *reports*. It completes a task of *ended*."""
    from claudlobby.plane.emit_api import emit_batch
    from claudlobby.report_payload import ReportLink, ReportPayload, encode_report_facts

    for i, (task_id, assignment_id, url) in enumerate(reports, start=1):
        status = "completed" if task_id in ended else "progress"
        facts = encode_report_facts(
            ReportPayload(status, summary="Written down", pr_role="authored", pr_url=url),
            fleet="example", sender="bot:example/worker", recipient="bot:example/manager",
            msg_id=f"msg_{i:032x}", event_ids=(f"ev_{2 * i:032x}", f"ev_{2 * i + 1:032x}"),
            occurred_at="2000-01-01T12:00:00Z", link=ReportLink(task_id, assignment_id, status))
        emit_batch(root, facts, require_commit=True)


@pytest.fixture
def github(monkeypatch):
    """Stands in for `gh`. GitHub knows the pull requests in ``pulls``, by link; ``asked`` has the links of each
    question, ``calls`` its arguments. As the real one does, it answers null for one it can't find, prints the rest,
    and ends with 1. An ``outage`` is what every call meets instead: an exception, or gh's exit status and output."""
    from claudlobby import review_queries

    here = SimpleNamespace(pulls={}, asked=[], calls=[], outage=None)
    run = review_queries.subprocess.run

    def gh(command, **options):
        if command[0] != "gh":
            return run(command, **options)
        assert command[1:-1] == ["api", "graphql", "--hostname", "github.com", "-f"]
        assert 0 < options["timeout"] <= 10
        found = re.findall(r'(\w+):repository\(owner:"([^"]+)",name:"([^"]+)"\)'
                           r"\{pullRequest\(number:(\d+)\)\{state mergedAt\}\}", command[-1])
        links = {alias: f"https://github.com/{owner}/{name}/pull/{number}" for alias, owner, name, number in found}
        here.asked.append(list(links.values()))
        here.calls.append(command[1:])
        if isinstance(here.outage, Exception):
            raise here.outage
        status, out = here.outage or (0, None)
        if out is None:
            data = {alias: {"pullRequest": here.pulls[link]} if link in here.pulls else None
                    for alias, link in links.items()}
            status, out = int(None in data.values()), json.dumps({"data": data})
        return subprocess.CompletedProcess(command, status, out, "gh: said why" if status else "")

    monkeypatch.setattr(review_queries.subprocess, "run", gh)
    return here


MERGED = {"state": "MERGED", "mergedAt": "2000-01-01T12:00:00Z"}
CLOSED = {"state": "CLOSED", "mergedAt": None}
OPEN = {"state": "OPEN", "mergedAt": None}


def test_task_show_reads_each_reported_pr_and_preserves_the_task(active, github, capsys):
    from claudlobby.activation_identity import read_current_identity_bindings

    root, host = active
    fleet = read_current_identity_bindings(root, "example", package=host.package)["fleet_uid"]
    task_id, assignment_id = "wi_" + "a" * 32, "asg_" + "b" * 32
    other_id, other_assignment = "wi_" + "c" * 32, "asg_" + "d" * 32
    with sqlite3.connect(db_file(root)) as conn:
        for tid, aid in ((task_id, assignment_id), (other_id, other_assignment)):
            _task(conn, tid, fleet_uid=fleet)
            _assignment(conn, aid, tid, fleet_uid=fleet)

    urls = [_PULL + str(n) for n in range(1, 7)]
    unsupported = ["https://example.invalid/repo/pull/1", _PULL + "1/../2", _PULL + "1/%2e%2e/2"]
    duplicate = "https://github.com/Example/Repo/pull/1/files#discussion"
    _report_prs(root, [*((task_id, assignment_id, url) for url in [*urls, duplicate, *unsupported]),
                       (other_id, other_assignment, _PULL + "7")])

    github.pulls = {  # GitHub finds no fourth one
        urls[0]: MERGED,
        urls[1]: CLOSED,
        urls[2]: OPEN,
        urls[4]: {"state": "CLOSED"},
        urls[5]: {"state": "OPEN", "mergedAt": "inconsistent"},
    }
    result = _call(capsys, root, "task", "show", task_id)
    assert result["command"] == "task.show" and result["error"] is None
    assert github.asked == [urls]
    assert result["data"]["task"]["state"] == "active"
    outcomes = result["data"]["pull_requests"]
    assert [item["url"] for item in outcomes] == [*urls, *unsupported]
    assert [item["state"] for item in outcomes[:3]] == ["merged", "closed_unmerged", "open"]
    assert all(item["state"] == "unknown" for item in outcomes[3:])
    assert main(["--root", str(root), "task", "show", task_id]) == 0
    plain = capsys.readouterr().out
    assert f"{urls[0]}\tmerged" in plain and f"{urls[1]}\tclosed without merging" in plain


def _events_printed(value) -> list:
    """The `event_id` of every event object anywhere in a printed result: an object with
    `event` and `event_id`. A task, assignment or issue record, an escalation row and a
    report carry no `event` key, so none of them is counted."""
    if isinstance(value, dict):
        own = [value["event_id"]] if "event" in value and "event_id" in value else []
        return own + [found for item in value.values() for found in _events_printed(item)]
    if isinstance(value, list):
        return [found for item in value for found in _events_printed(item)]
    return []


def _check_page(printed, page, tasks) -> list:
    """One printed page of tasks (`page` holds its `items` and `events`) against the
    reducer's own `tasks`; returns main's task records, as main printed them."""
    # The printed result, parsed whole: an event object anywhere in it is counted.
    found = _events_printed(printed)
    assert len(found) == len(set(found)), "an event is printed more than once"
    assert not any({"history", "terminal_event", "current_assignment"} & set(record)
                   for item in page["items"] for record in (item, *item["assignments"]))
    old = json.loads(json.dumps([asdict(task) for task in tasks]))
    # Main's whole records, lists in order, from this head's records and the page's events
    # with #2768's derivations and nothing else.
    assert [_old_task_show({"task": item, "events": page["events"]}) for item in page["items"]] == old
    # The page's events are the events main's records held, each once, in ingest order.
    keys = [(e["ingest_seq"], e["event_id"]) for e in page["events"]]
    assert keys == sorted(keys) and {event_id for _, event_id in keys} == set(_events_printed(old))
    return old


def test_task_list_prints_each_event_once_and_keeps_every_fact(active, capsys):
    root, host = active
    fleet = _event_plane(root, host)
    from claudlobby.task_queries import list_tasks

    def read(conn, flags, **query):
        assert main(["--root", str(root), "--json", "task", "list", *flags]) == 0
        data = json.loads(capsys.readouterr().out)["data"]
        page = list_tasks(conn, fleet_uid=fleet, **query)
        old = _check_page(data, data, page.items)
        assert data["next_cursor"] == page.next_cursor
        assert data["issues"] == json.loads(json.dumps([asdict(issue) for issue in page.issues]))
        return data, old

    with sqlite3.connect(db_file(root)) as conn:
        everything, old = read(conn, ("--state", "all"), state="all")
        # Main printed the event recorded under wi_other with wi_main's asg_a twice: in the
        # history of asg_a and in wi_other's. It is printed once, and both derive it.
        crossed = [e["event_id"] for e in everything["events"] if e["task_id"] == "wi_other"]
        assert len(crossed) == 1 and _events_printed(old).count(crossed[0]) == 2
        assert len(everything["events"]) == 7
        # Each page holds the events of its own tasks; a cursor continues as before.
        cursor, paged = None, []
        while True:
            flags = ("--state", "all", "--limit", "2", *(("--cursor", cursor) if cursor else ()))
            page, _ = read(conn, flags, state="all", limit=2, cursor=cursor)
            paged.append([item["task_id"] for item in page["items"]])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert paged == [["wi_main", "wi_other"], ["wi_two", "wi_one"], [TASK_HEX]]
        assert [item["task_id"] for item in read(conn, (), state="open")[0]["items"]] == [
            "wi_other", "wi_one", TASK_HEX]
    # The same task in the same shape from task list and task show.
    for item in everything["items"]:
        shown = _call(capsys, root, "task", "show", item["task_id"])["data"]
        assert shown["task"] == item
        held = {item["task_id"], *(a["assignment_id"] for a in item["assignments"])}
        closers = {item["terminal_event_id"], *(a["terminal_event_id"] for a in item["assignments"])}
        assert shown["events"] == [e for e in everything["events"] if e["task_id"] in held
                                   or e["assignment_id"] in held or e["event_id"] in closers]


def test_a_listed_line_says_who_holds_the_task_since_when_and_until_when(active, monkeypatch, capsys):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    zone = ZoneInfo("America/New_York")
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: zone, raising=False)
    tasks = {"held": (worker, "2099-01-02T15:00:00Z"), "late": (worker, "2026-09-02T00:00:00Z"),
             "open_ended": (worker, None), "person": ("actor_person", None), "gone": ("actor_gone", None),
             "nobody": None, "done": (worker, "2026-09-02T00:00:00Z"), "two": (worker, None)}
    with sqlite3.connect(db_file(root)) as conn:
        conn.execute("INSERT INTO identity_registry (uid, kind, alias, first_seen, last_seen) "
                     "VALUES ('actor_person', 'actor', ?, 't', 't')", ("human:al\x1bex",))
        for name, held in tasks.items():
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            if held:
                _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
                conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=? WHERE work_item_id=?",
                             (*held, f"wi_{name}"))
        _event(conn, "wi_done", "asg_done", "completed", fleet_uid=fleet_uid, actor_uid=worker)
        # Two bots hold one task at once: the record does not say who has it.
        _assignment(conn, "asg_two_b", "wi_two", fleet_uid=fleet_uid)
        conn.execute("UPDATE assignments SET assignee_uid=? WHERE assignment_id='asg_two_b'",
                     (bindings["bots"][bindings["manager"]],))
        conn.execute("UPDATE work_items SET title=? WHERE work_item_id='wi_person'", ("Paint\tthe\ndoor",))
        conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:01Z'")

    def listed(*argv):
        assert main(["--root", str(root), "task", "list", *argv]) == 0
        *rows, said, _ = capsys.readouterr().out.splitlines()
        assert said == "The whole team's record, not only this list, has 1 issue (1 blocking)."  # wi_two's
        return {line.split("\t")[0]: line for line in rows}

    since = "since 2026-08-31 20:00 EDT"
    unheld = "since —\tdue —\tKeep my title"
    assert listed("--state", "all") == {
        "wi_held": f"wi_held\tassigned\tworker\t{since}\tdue 2099-01-02 10:00 EST\tKeep my title",
        "wi_late": f"wi_late\tassigned\tworker\t{since}\tdue 2026-09-01 20:00 EDT late\tKeep my title",
        "wi_open_ended": f"wi_open_ended\tassigned\tworker\t{since}\tdue —\tKeep my title",
        "wi_person": f"wi_person\tassigned\thuman:al\\u001bex\t{since}\tdue —\tPaint\\tthe\\ndoor",
        "wi_gone": f"wi_gone\tassigned\tactor_gone\t{since}\tdue —\tKeep my title",
        "wi_nobody": f"wi_nobody\tqueued\tnobody\t{unheld}",
        "wi_done": f"wi_done\tcompleted\t—\t{unheld}",
        "wi_two": f"wi_two\tunresolved\tunknown\t{unheld}",
    }
    assert set(listed("--bot", "worker", "--state", "assigned")) == {"wi_held", "wi_late", "wi_open_ended"}
    # A deadline is late, or not, at the moment the list is of.
    assert listed("--as-of", "2026-09-01T12:00:00Z")["wi_late"].split("\t")[4] == "due 2026-09-01 20:00 EDT"

    def unreadable():
        raise OSError("no zone file")

    monkeypatch.setattr("claudlobby.plain_words.local_zone", unreadable)
    assert listed()["wi_held"].split("\t")[3:5] == ["since 2026-09-01 00:00 UTC", "due 2099-01-02 15:00 UTC"]


@pytest.mark.parametrize("zone, recorded", [("Europe/Berlin", "9999-12-31T23:59:59Z"),
                                            ("America/New_York", "0001-01-01T00:00:00Z")])
def test_a_deadline_the_zone_cannot_write_is_listed_as_recorded(active, monkeypatch, capsys, zone, recorded):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: ZoneInfo(zone))
    with sqlite3.connect(db_file(root)) as conn:
        for name, deadline in (("far", recorded), ("near", "2099-01-02T15:00:00Z")):
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
            conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=? WHERE work_item_id=?",
                         (worker, deadline, f"wi_{name}"))

    assert main(["--root", str(root), "task", "list"]) == 0
    due = {line.split("\t")[0]: line.split("\t")[4] for line in capsys.readouterr().out.splitlines()}
    assert due["wi_far"] == f"due {recorded}" + (" late" if recorded.startswith("0001") else "")
    assert due["wi_near"].startswith("due 2099-01-02 ")
    assert main(["--root", str(root), "--json", "task", "list"]) == 0
    assert len(json.loads(capsys.readouterr().out)["data"]["items"]) == 2


@pytest.mark.parametrize("outage", [
    FileNotFoundError("gh"), subprocess.TimeoutExpired(["gh"], 10), (4, ""), (1, '{"message": "Bad credentials"}'),
    (1, '{"data": null, "errors": [{"type": "RATE_LIMITED"}]}'), (0, "<html>unavailable</html>"), (0, "[]")],
    ids=["no gh", "no answer in time", "not signed in", "login refused", "a limit", "not JSON", "another shape"])
def test_a_pull_request_github_says_nothing_about_reads_unknown(github, outage):
    from claudlobby.review_queries import fetch_pr_outcomes

    github.pulls, github.outage = {_PULL + "1": MERGED}, outage
    assert fetch_pr_outcomes([_PULL + "1"]) == [{"url": _PULL + "1", "state": "unknown"}]
    assert github.asked == [[_PULL + "1"]]


def test_pull_requests_are_asked_about_together_with_a_question_for_each_owner(github):
    """A bot can have another login for each owner, so its gh refuses a call that names several."""
    from claudlobby import review_queries
    fetch_pr_outcomes = review_queries.fetch_pr_outcomes

    other = "https://github.com/another/thing/pull/1"
    links = [_PULL + "1", other, "https://github.com/Example/second.repo/pull/2/files", _PULL + "1#top", _PULL + "3"]
    github.pulls = {_PULL + "1": MERGED, other: OPEN, "https://github.com/example/second.repo/pull/2": CLOSED}
    assert [(row["url"], row["state"]) for row in fetch_pr_outcomes(links)] == [
        (links[0], "merged"), (other, "open"), (links[2], "closed_unmerged"), (links[4], "unknown")]
    assert github.asked == [[_PULL + "1", "https://github.com/example/second.repo/pull/2", _PULL + "3"], [other]]
    reader = Path(review_queries.__file__).parent / "_runtime_scripts" / "gh-command.py"
    assert [subprocess.run([sys.executable, "-S", "-E", "-B", str(reader), "owner", *call], capture_output=True,
                           text=True, check=True).stdout.strip() for call in github.calls] == ["example", "another"]

    github.asked.clear()
    many = [f"{_PULL}{number}" for number in range(1, 502)]
    github.pulls = dict.fromkeys(many, OPEN)
    assert {row["state"] for row in fetch_pr_outcomes(many)} == {"open"}
    assert [len(links) for links in github.asked] == [250, 250, 1]


def test_the_merged_list_has_the_open_tasks_whose_pull_requests_are_merged(active, github, capsys):
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet_uid = bindings["bots"]["worker"], bindings["fleet_uid"]
    elsewhere = "https://example.invalid/repo/merge/1"
    tasks = {  # each task's pull requests
        "merged": [1], "replaced": [2, 1], "one_still_open": [1, 3], "closed": [2], "gone": [4],
        "one_gone": [1, 4], "open_and_gone": [3, 4], "elsewhere": [elsewhere], "without": [], "ended": [1]}
    names = {name: f"wi_{number:032x}" for number, name in enumerate(tasks, start=1)}
    links = {name: [_PULL + str(pull) if isinstance(pull, int) else pull for pull in pulls]
             for name, pulls in tasks.items()}
    with sqlite3.connect(db_file(root)) as conn:
        for name, task_id in names.items():
            _task(conn, task_id, fleet_uid=fleet_uid)
            _assignment(conn, task_id.replace("wi_", "asg_"), task_id, fleet_uid=fleet_uid)
        conn.execute("UPDATE assignments SET assignee_uid=?", (worker,))
    _report_prs(root, [(names[name], names[name].replace("wi_", "asg_"), url)
                       for name, urls in links.items() for url in urls], ended=[names["ended"]])
    github.pulls = {_PULL + "1": MERGED, _PULL + "2": CLOSED, _PULL + "3": OPEN}

    def listed(*argv):
        assert main(["--root", str(root), "task", "list", *argv]) == 0
        return capsys.readouterr().out.splitlines()

    # Without the option nobody asks GitHub, and the answer has the fields it had.
    plain = {line.split("\t")[0]: line for line in listed()}
    everything = _call(capsys, root, "task", "list")["data"]
    assert github.asked == [] and set(plain) == set(names.values()) - {names["ended"]}
    assert not {"checked", "not_known"} & set(everything)

    line = {name: plain[names[name]] + "\t" for name in names if name != "ended"}
    merged, closed, gone = f"{_PULL}1 merged", f"{_PULL}2 closed without merging", f"{_PULL}4 unknown"
    assert listed("--merged") == [
        line["merged"] + merged,
        line["replaced"] + f"{closed}, {merged}",
        "not known\t" + line["gone"] + gone,
        "not known\t" + line["one_gone"] + f"{merged}, {gone}",
        "not known\t" + line["elsewhere"] + f"{elsewhere} unknown",
        "Tasks on this page: 9. With a pull request: 8, of them 2 merged, 3 not merged, 3 not known. "
        "This is the last page.",
    ]
    assert github.asked == [[_PULL + str(number) for number in (1, 2, 3, 4)]]

    data = _call(capsys, root, "task", "list", "--merged")["data"]
    assert set(data) == {*everything, "checked", "not_known"}
    as_listed = {item["task_id"]: item for item in everything["items"]}
    pull = {number: {"url": _PULL + str(number), "state": state}
            for number, state in ((1, "merged"), (2, "closed_unmerged"), (4, "unknown"))}
    assert data["items"] == [
        {**as_listed[names["merged"]], "pull_requests": [pull[1]]},
        {**as_listed[names["replaced"]], "pull_requests": [pull[2], pull[1]]}]
    assert {event["task_id"] for event in data["events"]} == {names["merged"], names["replaced"]}
    assert data["not_known"] == [
        {"task_id": names[name], "title": "Keep my title", "pull_requests": pulls} for name, pulls in (
            ("gone", [pull[4]]), ("one_gone", [pull[1], pull[4]]),
            ("elsewhere", [{"url": elsewhere, "state": "unknown"}]))]
    assert data["checked"] == {
        "tasks": 9, "with_pull_requests": 8, "merged": 2, "not_merged": 3, "not_known": 3}
    assert data["next_cursor"] is None

    # A page of its own is asked about on its own, and says that the list goes on.
    github.asked.clear()
    first = _call(capsys, root, "task", "list", "--merged", "--limit", "1")["data"]
    assert [item["task_id"] for item in first["items"]] == [names["merged"]] and github.asked == [[_PULL + "1"]]
    assert first["checked"]["tasks"] == 1 and first["next_cursor"]
    assert listed("--merged", "--limit", "1")[1:] == [
        "Tasks on this page: 1. With a pull request: 1, of them 1 merged, 0 not merged, 0 not known. "
        "The list goes on: --cursor continues it.",
        f"next_cursor: {first['next_cursor']}"]
    second = listed("--merged", "--limit", "1", "--cursor", first["next_cursor"])
    assert second[0] == line["replaced"] + f"{closed}, {merged}"

    # GitHub says nothing: that is no "not merged".
    github.outage = OSError("no network")
    lines = listed("--merged")
    assert [text.split("\t")[0] for text in lines[:-1]] == ["not known"] * 8
    assert "8, of them 0 merged, 0 not merged, 8 not known" in lines[-1]


def test_the_merged_list_is_of_todays_open_tasks(active, github, capsys):
    root, _ = active
    zone = "2026-09-01T00:00:00Z"
    for argv, other in ((["--since", zone], "--since"), (["--as-of", zone], "--as-of"),
                        *((["--state", state], f"--state {state}")
                          for state in ("completed", "failed", "cancelled", "all"))):
        refused = _call(capsys, root, "task", "list", "--merged", *argv, expected=2)["error"]
        assert (refused["code"], refused["message"]) == (
            "invalid_argument", f"--merged and {other} can't be used together")
    assert github.asked == []
    # Nothing to ask about: the page says so.
    assert main(["--root", str(root), "task", "list", "--merged", "--state", "active"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Tasks on this page: 0. With a pull request: 0. This is the last page."]
    assert github.asked == []


def _report(root, n, task_id, assignment_id, transition, words, at="2026-09-01T10:00:00Z", **also):
    """Record worker's report *n* on a task, as `assignment progress` and its like record one."""
    from claudlobby.plane.emit_api import emit_batch
    from claudlobby.report_payload import ReportLink, ReportPayload, encode_report_facts

    status = "blocked" if transition in ("returned_blocked", "blocked_waiting") else transition
    field = "reason" if status in ("blocked", "failed") else "summary"
    emit_batch(root, encode_report_facts(
        ReportPayload(status, **{field: words}, **also), fleet="example", sender="bot:example/worker",
        recipient="bot:example/manager", msg_id=f"msg_{n:032x}",
        event_ids=(f"ev_{2 * n:032x}", f"ev_{2 * n + 1:032x}"), occurred_at=at,
        link=ReportLink(task_id, assignment_id, transition)), require_commit=True)


def _shown(capsys, root, reference):
    """The lines `task show` prints for a person."""
    assert main(["--root", str(root), "task", "show", reference]) == 0
    return capsys.readouterr().out.splitlines()


def _team_in_new_york(active, monkeypatch):
    """The made-up team's identities, with times read in New York."""
    from claudlobby.activation_identity import read_current_identity_bindings

    root, host = active
    zone = ZoneInfo("America/New_York")
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: zone)
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    return (root, bindings["fleet_uid"], bindings["bots"]["worker"], bindings["manager"],
            bindings["bots"][bindings["manager"]])


def test_task_show_says_who_has_the_task_or_how_it_ended_and_what_was_last_reported(active, monkeypatch, capsys):
    root, fleet, worker, manager_name, manager = _team_in_new_york(active, monkeypatch)
    names = ("held", "person", "nobody", "done", "failed", "dropped", "handed", "two", "odd")
    wi = {name: f"wi_{n:032x}" for n, name in enumerate(names, start=1)}  # a report takes a whole ID
    asg = {name: f"asg_{n:032x}" for n, name in enumerate(names, start=1)}
    conn = sqlite3.connect(db_file(root))
    with conn:
        conn.execute("INSERT INTO identity_registry (uid, kind, alias, first_seen, last_seen) "
                     "VALUES ('actor_person', 'actor', 'human:alex', 't', 't')")
        for name in names:
            _task(conn, wi[name], fleet_uid=fleet)
            if name != "nobody":
                _assignment(conn, asg[name], wi[name], fleet_uid=fleet)
        conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=NULL", (worker,))
        conn.execute("UPDATE assignments SET expected_by='2099-01-02T15:00:00Z' WHERE assignment_id=?", (asg["held"],))
        conn.execute("UPDATE assignments SET assignee_uid='actor_person', expected_by='2026-09-02T00:00:00Z' "
                     "WHERE assignment_id=?", (asg["person"],))
        _assignment(conn, "asg_two_b", wi["two"], fleet_uid=fleet)
        _event(conn, wi["odd"], asg["odd"], "accepted", emitter="claudlobby.tasks.v9", fleet_uid=fleet)  # a producer this version does not know
    _report(root, 1, wi["held"], asg["held"], "progress", "Started")
    _report(root, 2, wi["done"], asg["done"], "completed", "Done and checked")
    _report(root, 3, wi["failed"], asg["failed"], "failed", "The data never came")
    _report(root, 4, wi["dropped"], asg["dropped"], "progress", "Half done")
    _report(root, 5, wi["handed"], asg["handed"], "returned_blocked", "Cannot keep it")
    _report(root, 6, wi["held"], asg["held"], "progress", "Waiting for the test data")
    with conn:
        _assignment(conn, "asg_next", wi["handed"], fleet_uid=fleet)
        conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=NULL WHERE assignment_id='asg_next'",
                     (manager,))
        ended = _event(conn, wi["dropped"], None, "cancelled", fleet_uid=fleet, actor_uid=manager,
                       detail=json.dumps({"reason": "Nobody needs it"}))
        conn.execute("UPDATE events SET occurred_at='2026-09-01T11:00:00Z' WHERE event_id=?", (ended,))
    conn.close()

    since, at = "since 2026-08-31 20:00 EDT", "2026-09-01 06:00 EDT"
    expected = {
        "held": ["active", f"holder\tworker\t{since}\tdue 2099-01-02 10:00 EST",
                 f"report\t{at}\tworker\tWaiting for the test data"],
        "person": ["assigned", f"holder\thuman:alex\t{since}\tdue 2026-09-01 20:00 EDT late"],
        "nobody": ["queued", "holder\tnobody"],
        "done": ["completed", f"ended\tcompleted\t{at}\tby worker", f"report\t{at}\tworker\tDone and checked"],
        "failed": ["failed", f"ended\tfailed\t{at}\tby worker", f"report\t{at}\tworker\tThe data never came"],
        "dropped": ["cancelled", f"ended\tcancelled\t2026-09-01 07:00 EDT\tby {manager_name}\tNobody needs it",
                    f"report\t{at}\tworker\tHalf done"],
        "handed": ["assigned", f"holder\t{manager_name}\t{since}\tdue —",
                   f"report\t{at}\tworker\tCannot keep it"],
        "two": ["unresolved", "holder\tunknown\t2 assignments are open"],
        "odd": ["unresolved", "holder\tunknown"],
    }
    for name, (state, *lines) in expected.items():
        assert _shown(capsys, root, wi[name]) == [f"{wi[name]}\t{state}\tKeep my title", *lines], name
    # `task list` says the same of who holds a task, since when and until when.
    assert main(["--root", str(root), "task", "list", "--state", "all"]) == 0
    listed = {line.split("\t")[0]: line.split("\t")[2:5] for line in capsys.readouterr().out.splitlines()}
    for name in ("held", "person"):
        assert listed[wi[name]] == expected[name][1].split("\t")[1:], name


def test_task_show_puts_the_last_report_into_one_line_of_at_most_280_characters(active, monkeypatch, capsys):
    from claudlobby.task_state import TASK_EMITTER

    root, fleet, worker, _, _ = _team_in_new_york(active, monkeypatch)
    words = {"broken": "One\nTwo\x1b[2J\tThree", "long": "x" * 400, "quiet": None, "empty": ""}
    with sqlite3.connect(db_file(root)) as conn:
        for n, (name, said) in enumerate(words.items()):
            _task(conn, f"wi_{name}", fleet_uid=fleet)
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet)
            _event(conn, f"wi_{name}", f"asg_{name}", "progress", emitter=TASK_EMITTER, fleet_uid=fleet,
                   actor_uid=worker, source_ref=f"report:msg_{n:032x}",
                   detail=json.dumps({"progress": 10} if said is None else {"summary": said}))
        conn.execute("UPDATE events SET occurred_at='some day' WHERE work_item_id='wi_quiet'")

    at = "2026-08-31 20:00 EDT"
    assert {name: _shown(capsys, root, f"wi_{name}")[2] for name in words} == {
        "broken": f"report\t{at}\tworker\tOne Two\\u001b[2J Three",
        "long": f"report\t{at}\tworker\t" + "x" * 279 + "…",
        "quiet": "report\tsome day\tworker\t(result withheld)",
        "empty": f"report\t{at}\tworker\t",  # an older row can hold no more than that: kept, not withheld
    }
    events = _call(capsys, root, "task", "show", "wi_long")["data"]["events"]
    assert [json.loads(event["detail"])["summary"] for event in events] == ["x" * 400]


def test_assignment_show_says_the_task_who_holds_it_or_how_it_ended_and_its_last_report(active, monkeypatch, capsys):
    root, fleet, worker, manager_name, manager = _team_in_new_york(active, monkeypatch)
    names = ("held", "person", "blocked", "done", "failed", "dropped", "handed", "later", "returned", "expired",
             "replaced", "torn", "two")
    wi = {name: f"wi_{n:032x}" for n, name in enumerate(names, start=1)}  # a report takes a whole ID
    asg = {name: f"asg_{n:032x}" for n, name in enumerate(names, start=1)}
    after = {name: f"asg_{100 + n:032x}" for n, name in enumerate(names, start=1)}  # who came next
    conn = sqlite3.connect(db_file(root))

    def passed_on(name, assignee, assignment=None):
        """Another assignment of the same task, made at 11:00 UTC with no deadline."""
        assignment = assignment or after[name]
        _assignment(conn, assignment, wi[name], fleet_uid=fleet)
        conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=NULL, occurred_at='2026-09-01T11:00:00Z' "
                     "WHERE assignment_id=?", (assignee, assignment))

    def ending(name, event, assignment=True, **also):
        """An ending that no report carries, recorded at 11:00 UTC."""
        recorded = _event(conn, wi[name], asg[name] if assignment else None, event, fleet_uid=fleet, **also)
        conn.execute("UPDATE events SET occurred_at='2026-09-01T11:00:00Z' WHERE event_id=?", (recorded,))

    with conn:
        conn.execute("INSERT INTO identity_registry (uid, kind, alias, first_seen, last_seen) "
                     "VALUES ('actor_person', 'actor', 'human:alex', 't', 't')")
        for name in names:
            _task(conn, wi[name], fleet_uid=fleet)
            _assignment(conn, asg[name], wi[name], fleet_uid=fleet)
        conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=NULL", (worker,))
        conn.execute("UPDATE assignments SET expected_by='2099-01-02T15:00:00Z' WHERE assignment_id=?", (asg["held"],))
        conn.execute("UPDATE assignments SET assignee_uid='actor_person', expected_by='2026-09-02T00:00:00Z' "
                     "WHERE assignment_id=?", (asg["person"],))
        conn.execute("UPDATE work_items SET title=? WHERE work_item_id=?", ("Paint\x1b[2J\nthe door", wi["person"]))
        _assignment(conn, after["two"], wi["two"], fleet_uid=fleet)
    _report(root, 1, wi["held"], asg["held"], "progress", "Started")
    _report(root, 2, wi["blocked"], asg["blocked"], "blocked_waiting", "Waiting for access")
    _report(root, 3, wi["done"], asg["done"], "completed", "Done and checked")
    _report(root, 4, wi["failed"], asg["failed"], "failed", "The data never came")
    _report(root, 5, wi["dropped"], asg["dropped"], "progress", "Half done")
    _report(root, 6, wi["handed"], asg["handed"], "progress", "First half is in")
    _report(root, 7, wi["returned"], asg["returned"], "returned_blocked", "I lack the access this needs")
    _report(root, 8, wi["torn"], asg["torn"], "returned_blocked", "Cannot keep it")
    _report(root, 9, wi["held"], asg["held"], "progress", "Waiting for the test data")
    with conn:
        ending("dropped", "cancelled", assignment=False, actor_uid=manager,
               detail=json.dumps({"reason": "Nobody needs it"}))
        for name in ("handed", "later"):
            ending(name, "reassigned", actor_uid="actor_person", source_ref="request:r",
                   detail=json.dumps({"reason": "The release\nneeds \x1b[2J worker"}))
            passed_on(name, manager)
        ending("expired", "expired", emitter="attention-expiry",
               detail=json.dumps({"summary": "expired by the attention sweep"}))
        ending("replaced", "superseded", emitter="dispatch-task")
        passed_on("torn", manager)
        passed_on("torn", worker, f"asg_{200:032x}")
    conn.close()
    _report(root, 10, wi["handed"], after["handed"], "progress", "The successor's words")
    _report(root, 11, wi["later"], after["later"], "completed", "Finished by the successor")

    since, at, then = "since 2026-08-31 20:00 EDT", "2026-09-01 06:00 EDT", "2026-09-01 07:00 EDT"
    held_by = f"held by\tworker\t{since}"
    reassigned = f"ended\treassigned\t{then}\tby human:alex\tThe release needs \\u001b[2J worker"
    nothing = "instructions_state\tnone"
    expected = {
        "held": ["active", f"holder\tworker\t{since}\tdue 2099-01-02 10:00 EST",
                 f"report\t{at}\tworker\tWaiting for the test data", nothing],
        "person": ["assigned", f"holder\thuman:alex\t{since}\tdue 2026-09-01 20:00 EDT late"],
        "blocked": ["blocked", f"holder\tworker\t{since}\tdue —", f"report\t{at}\tworker\tWaiting for access",
                    nothing],
        "done": ["closed", held_by, f"ended\tcompleted\t{at}\tby worker",
                 f"report\t{at}\tworker\tDone and checked", nothing],
        "failed": ["closed", held_by, f"ended\tfailed\t{at}\tby worker",
                   f"report\t{at}\tworker\tThe data never came", nothing],
        "dropped": ["closed", held_by, f"ended\twithdrawn\t{then}\tby {manager_name}\tNobody needs it",
                    f"report\t{at}\tworker\tHalf done", nothing],
        "handed": ["closed", held_by, reassigned, f"holder now\t{manager_name}\tsince {then}\tdue —",
                   f"report\t{at}\tworker\tFirst half is in", nothing],
        "later": ["closed", held_by, reassigned, "holder now\t—", nothing],
        "returned": ["closed", held_by, f"ended\treturned\t{at}\tby worker", "holder now\tnobody",
                     f"report\t{at}\tworker\tI lack the access this needs", nothing],
        "expired": ["closed", held_by, f"ended\texpired\t{then}\tby unknown\texpired by the attention sweep",
                    "holder now\tnobody", nothing],
        "replaced": ["closed", held_by, f"ended\tsuperseded\t{then}\tby unknown\t(result missing)",
                     "holder now\tnobody", nothing],
        "torn": ["closed", held_by, f"ended\treturned\t{at}\tby worker",
                 "holder now\tunknown\t2 assignments are open", f"report\t{at}\tworker\tCannot keep it", nothing],
        "two": ["assigned", f"holder\tworker\t{since}\tdue —", nothing],
    }
    for name, (state, *lines) in expected.items():
        title = "Paint\\u001b[2J\\nthe door" if name == "person" else "Keep my title"
        assert main(["--root", str(root), "assignment", "show", asg[name]]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"{asg[name]}\t{state}\t{wi[name]}", f"task\t{title}", *lines], name

    def not_for_a_program(*args):
        raise AssertionError("--json built the lines a person reads")

    monkeypatch.setattr("claudlobby.commands.task_read._assignment_lines", not_for_a_program)
    data = _call(capsys, root, "assignment", "show", asg["handed"])["data"]
    assert sorted(data) == ["assignment", "config_fingerprint", "delivery", "events", "fleet", "instructions_state",
                            "manager", "source_revision", "task"]
    assert data["task"]["title"] == "Keep my title" and data["instructions_state"] == "none"
    unknown = "asg_" + "f" * 32  # exit statuses stay: 3 for an ID on no record, with and without --json
    assert _call(capsys, root, "assignment", "show", unknown, expected=3)["error"]["code"] == "not_found"
    assert main(["--root", str(root), "assignment", "show", unknown]) == 3
    assert capsys.readouterr().out == ""


def test_task_show_keeps_its_first_line_the_prefix_note_the_pull_requests_and_its_json(active, github, monkeypatch,
                                                                                       capsys):
    root, fleet, _, _, _ = _team_in_new_york(active, monkeypatch)
    held = "asg_" + "a" * 32
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, TASK_HEX, fleet_uid=fleet)
        _assignment(conn, held, TASK_HEX, fleet_uid=fleet)
    _report(root, 1, TASK_HEX, held, "progress", "Written down", pr_url=_PULL + "1", pr_role="authored")
    github.pulls = {_PULL + "1": OPEN}

    lines = _shown(capsys, root, "wi_c0ffee11")
    assert lines[0] == f"{TASK_HEX}\tactive\tKeep my title"
    assert [line.split("\t")[0] for line in lines[1:]] == [
        "holder", "report", f"resolved from prefix wi_c0ffee11: {TASK_HEX}", _PULL + "1"]
    assert lines[-1] == f"{_PULL}1\topen"

    def not_for_a_program(*args):
        raise AssertionError("--json built the lines a person reads")

    monkeypatch.setattr("claudlobby.commands.task_read._show_lines", not_for_a_program)
    data = _call(capsys, root, "task", "show", TASK_HEX)["data"]
    assert set(data) >= {"fleet", "manager", "task", "events", "pull_requests"}
    assert data["task"]["task_id"] == TASK_HEX and len(data["events"]) == 1



def _listed(capsys, root, *argv):
    """The lines `task list` prints for a person."""
    assert main(["--root", str(root), "task", "list", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _issues(root, count, blocking=None, *moment):
    """The two lines that `task list` prints where the record has issues."""
    command = shlex.join(["claudlobby", "--root", str(root), "--fleet", "example", "task", "list", "--state", "all",
                          *moment, "--json"])
    return [f"The whole team's record, not only this list, has {count} issue{'' if count == 1 else 's'} "
            f"({count if blocking is None else blocking} blocking).", f"inspect {command}"]


def _followed(capsys, line):
    """What the command on *line* answers, run as a shell would split it."""
    inspect, claudlobby, *argv = shlex.split(line)
    assert (inspect, claudlobby) == ("inspect", "claudlobby")
    assert main(argv) == 0
    return json.loads(capsys.readouterr().out)["data"]


def _example(active):
    """The made-up fleet's uid and its worker's."""
    from claudlobby.activation_identity import read_current_identity_bindings

    root, host = active
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    return root, bindings["fleet_uid"], bindings["bots"]["worker"]


SINCE = ("--state", "completed", "--since", "2026-09-11T00:00:00+02:00")


def test_an_empty_task_list_says_that_there_is_none_and_of_what(active, capsys):
    root, _, _ = _example(active)

    assert _listed(capsys, root) == ["No open tasks in fleet example."]
    assert _listed(capsys, root, "--state", "open") == ["No open tasks in fleet example."]
    assert _listed(capsys, root, "--state", "all") == ["No task in fleet example matches --state all."]
    assert _listed(capsys, root, "--bot", "worker") == ["No open task in fleet example matches --bot worker."]
    assert _listed(capsys, root, "--state", "blocked", "--bot", "worker") == [
        "No task in fleet example matches --state blocked --bot worker."]
    assert _listed(capsys, root, *SINCE) == [
        "No task in fleet example matches --state completed --since 2026-09-11T00:00:00+02:00."]
    assert _listed(capsys, root, *SINCE, "--bot", "worker") == [
        "No task in fleet example matches --state completed --bot worker --since 2026-09-11T00:00:00+02:00."]
    with sqlite3.connect(db_file(root)) as conn:  # as-of needs a record that says when it starts
        conn.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at) VALUES ('ledger_start', 'events', "
                     "'2026-09-01T00:00:00Z')")
        conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:00Z'")
    moment = datetime.now(timezone.utc).isoformat()
    assert _listed(capsys, root, "--as-of", moment) == [f"No open task in fleet example matches --as-of {moment}."]


def test_an_empty_later_page_says_that_there_is_no_further_task(active, capsys):
    root, fleet_uid, worker = _example(active)
    conn = sqlite3.connect(db_file(root))  # one connection: the helpers number their rows by it
    with conn:
        for name in ("first", "second"):
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
    page = _call(capsys, root, "task", "list", "--limit", "1")["data"]
    [rest] = {"wi_first", "wi_second"} - {item["task_id"] for item in page["items"]}
    with conn:  # it ends between the two reads
        _assignment(conn, "asg_rest", rest, fleet_uid=fleet_uid)
        _event(conn, rest, "asg_rest", "completed", fleet_uid=fleet_uid, actor_uid=worker,
               detail=json.dumps({"summary": "Done."}))

    assert _listed(capsys, root, "--limit", "1", "--cursor", page["next_cursor"]) == [
        "No further open task in fleet example."]


def test_an_empty_task_list_claims_no_none_where_a_part_could_not_be_read(active, capsys):
    root, fleet_uid, worker = _example(active)
    conn = sqlite3.connect(db_file(root))  # one connection: the helpers number their rows by it

    def unjudged(name):
        """A finish written by a version nobody knows: the task's state can't be told."""
        with conn:
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
            _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet_uid)
            _event(conn, f"wi_{name}", f"asg_{name}", "completed", fleet_uid=fleet_uid, actor_uid=worker,
                   detail=json.dumps({"summary": "Done."}))
            conn.execute("UPDATE events SET emitter='claudlobby.tasks.v9', occurred_at='2026-09-12T08:00:00+00:00' "
                         "WHERE work_item_id=?", (f"wi_{name}",))

    unjudged("one")
    assert len(_call(capsys, root, "task", "list")["data"]["issues"]) == 1
    assert _listed(capsys, root) == ["No open tasks in fleet example.", *_issues(root, 1)]
    assert _call(capsys, root, "task", "list", *SINCE)["data"]["unread"] == ["example"]
    assert _listed(capsys, root, *SINCE) == [
        "Some of this team's tasks could not be read, so more may have ended than are listed."]
    unjudged("two")
    assert _listed(capsys, root, "--state", "blocked") == [
        "No task in fleet example matches --state blocked.", *_issues(root, 2)]


def test_a_task_list_with_tasks_also_says_that_the_record_has_issues(active, capsys):
    root, fleet_uid, worker = _example(active)
    conn = sqlite3.connect(db_file(root))  # one connection: the helpers number their rows by it
    with conn:
        for name in ("first", "second"):
            _task(conn, f"wi_{name}", fleet_uid=fleet_uid)
        _assignment(conn, "asg_first", "wi_first", fleet_uid=fleet_uid)
        conn.execute("UPDATE assignments SET assignee_uid=?", (worker,))
    shown = _listed(capsys, root)
    assert [line.split("\t")[0] for line in shown] == ["wi_first", "wi_second"]  # a clean record: tasks only

    with conn:  # a finish written by a version nobody knows: this task's state can't be told
        _task(conn, "wi_odd", fleet_uid=fleet_uid)
        _assignment(conn, "asg_odd", "wi_odd", fleet_uid=fleet_uid)
        _event(conn, "wi_odd", "asg_odd", "completed", fleet_uid=fleet_uid, actor_uid=worker,
               detail=json.dumps({"summary": "Done."}))
        conn.execute("UPDATE events SET emitter='claudlobby.tasks.v9' WHERE work_item_id='wi_odd'")
    also = _issues(root, 1)

    assert _listed(capsys, root) == [*shown, *also]
    assert _listed(capsys, root, "--bot", "worker") == [shown[0], *also]  # the whole team's, whatever the filter
    result = _call(capsys, root, "task", "list", "--limit", "1")  # the JSON and the exit status say it as they did
    assert sorted(result["data"]) == ["bot", "config_fingerprint", "events", "fleet", "issues", "items", "manager",
                                      "next_cursor", "source_revision"]
    [issue] = result["data"]["issues"]
    assert (issue["task_id"], issue["blocking"]) == ("wi_odd", True)
    assert "whole team" not in json.dumps(result) and "inspect" not in json.dumps(result)
    cursor = result["data"]["next_cursor"]
    assert _listed(capsys, root, "--limit", "1") == [shown[0], *also, f"next_cursor: {cursor}"]
    assert _listed(capsys, root, "--limit", "1", "--cursor", cursor) == [shown[1], *also]
    assert _listed(capsys, root, "--merged") == [
        "Tasks on this page: 2. With a pull request: 0. This is the last page.", *also]

    # The command shows the task that the list left out, and its issue.
    found = _followed(capsys, also[-1])
    assert found["issues"] == [issue]
    assert [item["task_id"] for item in found["items"] if item["state"] is None] == ["wi_odd"]


def test_issues_that_block_nothing_are_not_an_alarm_and_the_command_keeps_the_moment(active, capsys):
    root, fleet_uid, _ = _example(active)
    conn = sqlite3.connect(db_file(root))  # one connection: the helpers number their rows by it
    with conn:
        _task(conn, "wi_one", fleet_uid=fleet_uid)
        _assignment(conn, "asg_one", "wi_one", fleet_uid=fleet_uid)
        conn.execute("UPDATE assignments SET occurred_at='some day'")  # only a list of a past moment needs the time
        conn.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at) VALUES ('ledger_start', 'events', "
                     "'2026-09-01T00:00:00Z')")
        conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:00Z'")
    assert len(_listed(capsys, root)) == 1  # now: no issue

    then = ("--as-of", "2026-09-05\n12:00:00+00:00")  # read as a time, but it would cut the command in two
    moment = ("--as-of", "2026-09-05T12:00:00.000000Z")
    lines = _listed(capsys, root, *then)
    assert lines[1:] == _issues(root, 1, "none", *moment)
    [issue] = _followed(capsys, lines[-1])["issues"]
    assert (issue["code"], issue["blocking"]) == ("unreadable_time", False)

    with conn:  # and one that blocks: two bots hold the same task
        _task(conn, "wi_two", fleet_uid=fleet_uid)
        for name in ("a", "b"):
            _assignment(conn, f"asg_{name}", "wi_two", fleet_uid=fleet_uid)
    assert _listed(capsys, root, *then)[1:] == _issues(root, 2, 1, *moment)


class TestARootThatAShellWouldSplit:
    @pytest.fixture
    def tmp_path(self, tmp_path_factory):  # noqa: F811 — the root of `active` below
        return tmp_path_factory.mktemp("it's $(a) root")

    def test_the_command_can_be_copied_as_it_stands(self, active, capsys):
        root, fleet_uid, _ = _example(active)
        assert " " in str(root)
        with sqlite3.connect(db_file(root)) as conn:  # two hold it at once: the record does not say who has it
            _task(conn, "wi_two", fleet_uid=fleet_uid)
            for name in ("a", "b"):
                _assignment(conn, f"asg_{name}", "wi_two", fleet_uid=fleet_uid)
        lines = _listed(capsys, root)
        assert lines == ["No open tasks in fleet example.", *_issues(root, 1)]
        assert [item["task_id"] for item in _followed(capsys, lines[-1])["items"]] == ["wi_two"]
        hint = _call(capsys, root, "task", "list", "--bot", "nobody", expected=3)["error"]["hint"]
        assert shlex.split(hint) == ["inspect", "claudlobby", "--root", str(root), "--fleet", "example", "bot", "list"]


def test_a_command_quotes_the_root_and_the_team_for_a_shell():
    from claudlobby.commands.task_read import _command

    said = _command(Path("/srv/it's $(a) root"), "blue; team", "bot", "list")
    assert subprocess.run(["sh", "-c", f"printf '%s\\n' {said}"], capture_output=True, text=True,
                          check=True).stdout.splitlines() == [
        "claudlobby", "--root", "/srv/it's $(a) root", "--fleet", "blue; team", "bot", "list"]


def test_the_command_names_the_root_that_was_found_when_none_was_given(active, capsys, monkeypatch):
    root, fleet_uid, _ = _example(active)
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_two", fleet_uid=fleet_uid)
        for name in ("a", "b"):
            _assignment(conn, f"asg_{name}", "wi_two", fleet_uid=fleet_uid)
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    assert main(["task", "list"]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == _issues(root, 1)
    assert main(["task", "list", "--bot", "nobody"]) == 3
    assert "inspect claudlobby --fleet example bot list" in capsys.readouterr().err


def test_an_empty_task_list_prints_the_json_and_exit_status_it_did(active, capsys):
    root, _, _ = _example(active)

    assert main(["--root", str(root), "--json", "task", "list"]) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    data = result["data"]
    assert out == json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n"
    assert {key: result[key] for key in ("command", "error", "ok", "request_id", "schema_version")} == {
        "command": "task.list", "error": None, "ok": True, "request_id": None, "schema_version": 1}
    assert sorted(data) == ["bot", "config_fingerprint", "events", "fleet", "issues", "items", "manager",
                            "next_cursor", "source_revision"]
    assert (data["bot"], data["events"], data["fleet"], data["issues"], data["items"], data["next_cursor"]) == (
        None, [], "example", [], [], None)
    assert not any(word in out for word in ("No open", "No task", "matches"))
