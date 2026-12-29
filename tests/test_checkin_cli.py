"""One selected-root check-in flow through the public CLI and real Plane."""

from dataclasses import replace
from datetime import datetime, timezone
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import context
from claudlobby.__main__ import main
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.plane.db import db_file
from claudlobby.isolation import transcript_slug
from tests.package_fixtures import source_package
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private socket root
from tests.test_checkin_contract import _decision
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_sprint_selection_record import _record as selection_record


@pytest.fixture
def active(cold, monkeypatch):  # noqa: F811 — fixture dependency
    root, release, plan, host = cold
    # Freeze real runner configuration into the selected plan used by this
    # public CLI fixture; the cold fixture's original plan has no runner.
    manifest = root / "fleet.yaml"
    manifest.write_text(manifest.read_text().replace(
        "worker: {expertise: [testing]}\n    manager: {expertise: [orchestration]}",
        "worker:\n      expertise: [testing]\n"
        "      autonomous_runner: {skill: /claudna:tech-debt, cadence: 1h, target_repo: org/repo}\n"
        "    manager:\n      expertise: [orchestration]\n"
        "      autonomous_runner: {skill: /claudna:tech-debt, cadence: 1h, target_repo: org/repo}"))
    effects = deepcopy(plan.effects)
    builder = ConfigPlanBuilder(root, fleets=plan.fleets, effects=effects)
    for path in plan.inputs:
        digest = builder.input_content(Path(path))
        if Path(path) == manifest:
            effects["fleet_sources"]["example"]["fleet"]["sha256"] = digest
    for change in plan.changes:
        target = Path(change.target)
        if change.after["kind"] == "directory":
            builder.directory(target)
        else:
            assert change.after["kind"] == "file"
            builder.file(target, plan.blob(change.after["sha256"]), mode=change.after["mode"])
    # Retire only this completed fixture's owned render before preparing the
    # changed authored inputs. This is test preparation, never a service action.
    import shutil
    shutil.rmtree(plan.directory)
    plan = builder.freeze(host.package.source_revision)
    from claudlobby import active_config
    snapshot = active_config.snapshot_from_plan(plan, release, host.package.source_revision,
        identities=host.snapshot["identities"], supervision=host.snapshot["supervision"])
    active_config.publish_current_config(snapshot, installation=release,
        expected_previous=host.snapshot["fingerprint"])
    host.snapshot = snapshot
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "BOT_ID", "BOT_NAME", "BOT_DIR",
                "FLEET_ROOT", "CLAUDLOBBY_RELEASE_ID"):
        monkeypatch.delenv(key, raising=False)
    package = host.package
    monkeypatch.setattr(context, "get_resources", lambda: package)
    # This fixture seals minimal native assets. Keep real reader/decoder logic
    # while selecting the private test tree's assets at the import boundary.
    from claudlobby import brief, env_tiers, paths
    load_module = paths.load_lib_module
    native = source_package().native
    monkeypatch.setattr(paths, "load_lib_module", lambda directory, name:
                        load_module(native if directory == release.native else directory, name))
    monkeypatch.setattr(brief, "load_dispatch_doors", lambda selected:
                        load_module(native, "dispatch-overdue.py"))
    monkeypatch.setattr(env_tiers, "resolve", lambda paths, bot_name=None, fleet_name=None: {})
    return root, release


def test_automation_public_commands_use_selected_runner_and_reject_worker_routing(active, capsys,
                                                                                     monkeypatch):
    root, release = active
    state_path = root / "state/fleet-state.json"
    state_path.write_text(json.dumps({"bots": {
        "manager": {"fleet": "example", "status": "idle"},
        "worker": {"fleet": "example", "status": "idle", "unrelated": "preserved"}},
        "other": {"preserved": True}}))
    initial = _call(capsys, root, "bot", "automation", "status", "worker")["data"]
    assert initial["eligible"] is True and initial["runs_recorded"] == 0

    pause_id = str(uuid4())
    paused = _call(capsys, root, "bot", "automation", "pause", "worker",
                   "--reason", "Human review", "--request-id", pause_id)["data"]
    assert paused["recording"] == "committed" and paused["state"]["ineligible_reason"] == "paused"
    replay = _call(capsys, root, "bot", "automation", "pause", "worker",
                   "--reason", "Human review", "--request-id", pause_id)["data"]
    assert replay["replayed"] is True and replay["recording"] == "unchanged"
    assert len(json.loads(state_path.read_text())["bots"]["worker"]["autonomous_runner_controls"]) == 1

    resumed = _call(capsys, root, "bot", "automation", "resume", "worker",
                    "--request-id", str(uuid4()))["data"]
    assert resumed["state"]["eligible"] is True
    recorded = _call(capsys, root, "bot", "automation", "record", "worker",
                     "--outcome", "completed", "--pr", "https://github.com/org/repo/pull/12",
                     "--request-id", str(uuid4()))["data"]
    assert recorded["state"]["runs_recorded"] == 1
    assert _call(capsys, root, "bot", "automation", "status", "worker")["data"]["last_run"][
        "pr_url"] == "https://github.com/org/repo/pull/12"
    stored = json.loads(state_path.read_text())
    assert stored["other"] == {"preserved": True} and stored["bots"]["worker"]["unrelated"] == "preserved"

    with monkeypatch.context() as generated:
        generated.setenv("CLAUDLOBBY_ROOT", str(root))
        generated.setenv("FLEET_NAME", "example")
        generated.setenv("BOT_ID", "worker")
        generated.setenv("CLAUDLOBBY_INSTALLATION", str(release.directory))
        refused = _call(capsys, root, "bot", "automation", "pause", "manager",
                        "--reason", "Wrong role", "--request-id", str(uuid4()), expected=4)
        assert refused["error"]["code"] == "conflict"
        assert "cannot update this bot" in refused["error"]["message"]
    assert json.loads(state_path.read_text()) == stored


def _call(capsys, root, *argv, expected=0):
    assert main(["--root", str(root), "--json", *argv]) == expected
    value = json.loads(capsys.readouterr().out)
    assert value["schema_version"] == 1 and value["ok"] is (expected == 0)
    return value


def _counts(root):
    with sqlite3.connect(db_file(root)) as conn:
        return (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])


def test_record_list_show_and_assignment_link_keep_exact_selected_scope(active, capsys, tmp_path,  # noqa: F811
                                                                        monkeypatch):
    root, release = active
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps(selection_record()), encoding="utf-8")
    assert _call(capsys, root, "checkin", "selection", "verify", str(selection))["data"]["verdict"] == "OK"
    mission = tmp_path / "mission.md"
    mission.write_text("**Current sprint focus:**\n\n1. Ship #4242\n", encoding="utf-8")
    assert _call(capsys, root, "checkin", "selection", "focus-refs", str(mission))["data"]["refs"] == ["4242"]
    decision = _decision(action="dispatch", project_key="example")
    file = tmp_path / "decision.json"
    file.write_text(json.dumps(decision), encoding="utf-8")
    request_id = str(uuid4())
    before = _counts(root)
    impossible = selection_record()
    impossible["cut"]["selected_ids"] = [999]
    selection.write_text(json.dumps(impossible), encoding="utf-8")
    assert _call(capsys, root, "checkin", "record", "--file", str(file),
                 "--selection-file", str(selection), "--request-id", request_id,
                 expected=2)["error"]["code"] == "invalid_argument"
    assert _counts(root) == before
    dry = _call(capsys, root, "checkin", "record", "--file", str(file),
                "--request-id", request_id, "--dry-run")
    assert dry["data"]["checkin_id"] is None and _counts(root) == before
    file.write_text('{"action":"coffee"}', encoding="utf-8")
    refused = _call(capsys, root, "checkin", "record", "--file", str(file),
                    "--request-id", request_id, expected=2)
    reasons = refused["data"]["reasons"]
    assert refused["error"]["code"] == "invalid_argument" and len(reasons) > 4
    assert f"({len(reasons)} defects)" in refused["error"]["message"]
    assert all(reason in refused["error"]["message"] for reason in reasons)
    assert _counts(root) == before
    file.write_text(json.dumps(decision), encoding="utf-8")
    # A genuinely empty backlog is recordable evidence, disclosed rather than refused.
    from tests.test_sprint_selection_record import _queries
    selection.write_text(json.dumps(selection_record(
        queries=_queries(filtered=0, unfiltered=0), candidates=[], selected_ids=[])), encoding="utf-8")
    assert _call(capsys, root, "checkin", "selection", "verify", str(selection))["data"]["verdict"] == "OK"
    assert _call(capsys, root, "checkin", "record", "--file", str(file), "--selection-file",
                 str(selection), "--request-id", request_id, "--dry-run")["data"]["validated"] is True

    # A worker session cannot record the fleet's check-in.
    with monkeypatch.context() as generated:
        for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_NAME": "example",
                           "BOT_ID": "worker", "CLAUDLOBBY_INSTALLATION": str(release.directory)}.items():
            generated.setenv(key, value)
        assert _call(capsys, root, "checkin", "record", "--file", str(file), "--request-id",
                     str(uuid4()), expected=4)["error"]["code"] == "conflict"
        generated.setenv("FLEET_NAME", "")
        empty = _call(capsys, root, "--fleet", "example", "checkin", "list", expected=2)["error"]
        assert "FLEET_NAME" in empty["hint"]
    assert _counts(root) == before

    recorded = _call(capsys, root, "checkin", "record", "--file", str(file),
                     "--request-id", request_id)
    checkin_id = recorded["data"]["checkin_id"]
    assert recorded["request_id"] == request_id and recorded["release_id"] == None
    assert recorded["data"]["actor"].startswith("human:")
    assert recorded["data"]["recording"] == "committed"
    assert recorded["data"]["request_persisted"] is True
    assert recorded["data"]["replayed"] is False
    after = _counts(root)
    replay = _call(capsys, root, "checkin", "record", "--file", str(file),
                   "--request-id", request_id)
    assert replay["data"]["replayed"] is True and replay["data"]["checkin_id"] == checkin_id
    assert _counts(root) == after
    listed = _call(capsys, root, "checkin", "list", "--last")["data"]["items"]
    assert len(listed) == 1 and listed[0]["checkin_id"] == checkin_id
    assert listed[0]["actor"] == recorded["data"]["actor"] and listed[0]["bot"] == ""
    assert _call(capsys, root, "checkin", "list", "--bot", "worker")["data"]["items"] == []
    summary = _call(capsys, root, "checkin", "list", "--summary")["data"]["summary"]
    assert summary["totals"]["checkins"] == 1
    assert _call(capsys, root, "checkin", "list", "--summary", "--limit", "1",
                 expected=2)["error"]["code"] == "invalid_argument"
    shown = _call(capsys, root, "checkin", "show", checkin_id)["data"]["decision"]
    assert shown["checkin_id"] == checkin_id and shown["record"]["action"] == "dispatch"

    admitted = _call(capsys, root, "task", "admit", "--title", "Selected work",
                     "--request-id", str(uuid4()))["data"]
    assigned = _call(capsys, root, "task", "assign", admitted["task_id"],
                     "--bot", "worker", "--checkin", checkin_id,
                     "--request-id", str(uuid4()))["data"]
    linked = _call(capsys, root, "checkin", "show", checkin_id)["data"]["decision"]
    assert [row["assignment_id"] for row in linked["dispatches"]] == [assigned["assignment_id"]]

    open_id = str(uuid4())
    stream = _call(capsys, root, "workstream", "open", "Human signoff",
                   "--request-id", open_id)["data"]["workstream_ids"][0]
    assert _call(capsys, root, "workstream", "open", "Human signoff",
                 "--request-id", open_id)["data"]["replayed"] is True
    assert _call(capsys, root, "workstream", "show", stream)["data"]["workstream"]["title"] == "Human signoff"
    _call(capsys, root, "workstream", "block", stream, "--on", "human:reviewer",
          "--note", "Awaiting signoff", "--request-id", str(uuid4()))
    listed_stream = _call(capsys, root, "workstream", "list")["data"]["workstreams"][stream]
    assert listed_stream["status"] == "blocked" and listed_stream["waiting_on"] == "human:reviewer"

    transcript_dir = Path.home() / ".claude/projects" / transcript_slug(root / "runtime/bots/worker")
    transcript_dir.mkdir(parents=True)
    (transcript_dir / "session.jsonl").write_text(json.dumps({
        "type": "assistant", "sessionId": "s-one", "timestamp": datetime.now(timezone.utc).isoformat(),
        "message": {"id": "m-one", "model": "claude-test", "usage": {
            "input_tokens": 11, "output_tokens": 7,
            "cache_creation_input_tokens": 3, "cache_read_input_tokens": 5}}}) + "\n")
    bot_usage = _call(capsys, root, "bot", "usage", "worker", "--since", "24h")
    assert [bot_usage["data"]["usage"][field] for field in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens")] == [11, 7, 3, 5]
    assert bot_usage["data"]["coverage"]["status"] == "observed"
    assert bot_usage["data"]["quota"]["status"] == "unavailable"
    assert bot_usage["data"]["shared_account_with_selected_fleet_bots"] == ["manager"]
    fleet_usage = _call(capsys, root, "fleet", "usage", "--since", "24h")
    assert fleet_usage["data"]["usage"]["input_tokens"] == 11
    assert fleet_usage["data"]["coverage"]["status"] == "partial"
    assert fleet_usage["data"]["coverage"]["bots_observed"] == 1
    assert _call(capsys, root, "fleet", "usage", "--since", "8d", expected=2)["error"]["code"] == "invalid_argument"

    # A recording outage leaves the attempt unrecorded; the same UUID then records exactly once.
    from claudlobby.plane import emit_api
    from claudlobby.request_receipts import locked_request

    def down(*_args, **_kwargs):
        raise OSError("Plane down")

    outage_id = str(uuid4())
    with monkeypatch.context() as outage:
        outage.setattr(emit_api, "emit_batch", down)
        failed = _call(capsys, root, "checkin", "record", "--file", str(file),
                       "--request-id", outage_id, expected=6)["error"]
    assert failed["code"] == "unavailable" and outage_id in failed["hint"]
    assert _call(capsys, root, "checkin", "list", "--summary")["data"]["summary"]["totals"]["checkins"] == 1
    retried = _call(capsys, root, "checkin", "record", "--file", str(file),
                    "--request-id", outage_id)["data"]
    assert retried["recording"] == "committed" and retried["replayed"] is False
    assert _call(capsys, root, "checkin", "record", "--file", str(file),
                 "--request-id", outage_id)["data"]["replayed"] is True
    file.write_text(json.dumps(_decision(action="nothing")), encoding="utf-8")
    reused = _call(capsys, root, "checkin", "record", "--file", str(file),
                   "--request-id", outage_id, expected=4)["error"]
    assert "new --request-id" in reused["hint"] and reused["retryable"] is False
    with locked_request(root, retried["fleet_uid"], request_id):
        busy = _call(capsys, root, "checkin", "record", "--file", str(file),
                     "--request-id", request_id, expected=4)["error"]
    assert busy["retryable"] is True and "already being processed" in busy["message"]

@pytest.fixture
def git_current(active, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from claudlobby import runtime_admission
    from tests.test_task_read_cli import _use_git_current

    root, _ = active
    root, package, snapshot = _use_git_current(
        (root, SimpleNamespace(package=context.get_resources())), monkeypatch)
    @contextmanager
    def admitted(*args, **kwargs):
        assert kwargs.get("expected_release") is None
        yield runtime_admission.GitCurrentRuntime(package.installation, snapshot["revision"],
                                                 snapshot["fingerprint"], snapshot)
    # Only native/executable admission is substituted. Scope, committed config,
    # authority, SQL, request receipts and canonical operation stay real.
    monkeypatch.setattr(runtime_admission, "mutation_admission", admitted)
    return root, package, snapshot


@pytest.mark.parametrize("kind", ["checkin", "workstream", "automation"])
def test_git_coordination_read_write_and_replay_ignore_historical_selection(
        git_current, kind, capsys, tmp_path):  # noqa: F811
    root, package, snapshot = git_current
    request_id = str(uuid4())
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps(_decision()))
    writes = {
        "checkin": ("checkin", "record", "--file", str(decision)),
        "workstream": ("workstream", "open", "Git coordination"),
        "automation": ("bot", "automation", "pause", "worker", "--reason", "Operator pause"),
    }
    reads = {"checkin": ("checkin", "list"), "workstream": ("workstream", "list"),
             "automation": ("bot", "automation", "status", "worker")}
    if kind == "automation":
        (root / "state/fleet-state.json").write_text(json.dumps({
            "bots": {"worker": {"fleet": "example", "status": "idle"}}}))
    first = _call(capsys, root, *writes[kind], "--request-id", request_id)
    after = _counts(root)
    replay = _call(capsys, root, *writes[kind], "--request-id", request_id)
    assert _counts(root) == after
    assert replay["data"]["replayed"] is True
    read = _call(capsys, root, *reads[kind])
    for result in (first, replay, read):
        assert result["release_id"] is None
        assert result["data"]["source_revision"] == snapshot["revision"]
        assert result["data"]["config_fingerprint"] == snapshot["fingerprint"]


@pytest.mark.parametrize("kind", ["checkin", "workstream", "automation", "compactions"])
def test_git_coordination_admitted_epoch_mismatch_precedes_any_effect(
        git_current, monkeypatch, capsys, tmp_path, kind):  # noqa: F811
    from contextlib import contextmanager
    from claudlobby import runtime_admission
    root, package, snapshot = git_current
    @contextmanager
    def changed(*args, **kwargs):
        yield runtime_admission.GitCurrentRuntime(package.installation, snapshot["revision"],
                                                 "f" * 64, snapshot)
    monkeypatch.setattr(runtime_admission, "mutation_admission", changed)
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps(_decision()))
    actions = {
        "checkin": ("checkin", "record", "--file", str(decision), "--request-id", str(uuid4())),
        "workstream": ("workstream", "open", "Never written", "--request-id", str(uuid4())),
        "automation": ("bot", "automation", "pause", "worker", "--reason", "Never written", "--request-id", str(uuid4())),
        "compactions": ("fleet", "compactions", "record"),
    }
    before = _counts(root)
    state = root / "state/fleet-state.json"
    previous = state.read_bytes() if state.exists() else None
    failure = _call(capsys, root, *actions[kind], expected=7)
    assert failure["error"]["code"] == "release_mismatch"
    assert _counts(root) == before
    assert (state.read_bytes() if state.exists() else None) == previous


def test_git_checkin_read_refuses_committed_epoch_change(git_current, monkeypatch, capsys):
    from claudlobby import active_config
    from claudlobby.commands import checkins
    root, package, snapshot = git_current
    original = checkins.collect_checkins
    def raced(*args, **kwargs):
        result = original(*args, **kwargs)
        changed = deepcopy(snapshot)
        changed["fleets"]["example"]["fleet"] += "\n# committed epoch changed\n"
        changed["fingerprint"] = active_config._fingerprint(changed)
        active_config.publish_current_config(changed, installation=package.installation,
                                             expected_previous=snapshot["fingerprint"])
        return result
    monkeypatch.setattr(checkins, "collect_checkins", raced)
    result = _call(capsys, root, "checkin", "list", expected=4)
    assert result["error"]["retryable"] is True
    assert result["data"]["source_revision"] == snapshot["revision"]


def test_git_usage_and_compactions_keep_shared_stamp(git_current, capsys):
    root, package, snapshot = git_current
    transcripts = Path.home() / ".claude/projects" / transcript_slug(root / "runtime/bots/worker")
    transcripts.mkdir(parents=True)
    at = datetime.now(timezone.utc).isoformat()
    (transcripts / "session.jsonl").write_text("\n".join(json.dumps(row) for row in [
        {"type": "assistant", "sessionId": "git-session", "timestamp": at,
         "message": {"id": "git-message", "model": "test-model", "usage": {
             "input_tokens": 11, "output_tokens": 7, "cache_creation_input_tokens": 0,
             "cache_read_input_tokens": 0}}},
        {"parentUuid": None, "logicalParentUuid": "p0", "isSidechain": False,
         "type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
         "level": "info", "compactMetadata": {"trigger": "manual", "preTokens": 20, "postTokens": 5},
         "uuid": "u1", "timestamp": at, "sessionId": "git-session"},
    ]) + "\n")
    usage = _call(capsys, root, "bot", "usage", "worker", "--since", "24h")
    recorded = _call(capsys, root, "fleet", "compactions", "record")
    assert usage["data"]["usage"]["input_tokens"] == 11
    assert recorded["data"]["recorded"] == 1
    assert _call(capsys, root, "fleet", "compactions", "record")["data"]["recorded"] == 0
    for result in (usage, recorded):
        assert result["release_id"] is None
        assert result["data"]["source_revision"] == snapshot["revision"]
        assert result["data"]["config_fingerprint"] == snapshot["fingerprint"]


def _text(capsys, root, *argv) -> list[str]:
    """What a person at a terminal is shown: the lines without `--json`."""
    assert main(["--root", str(root), *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _recorded(capsys, root, tmp_path, **decision) -> str:
    file = tmp_path / "decision.json"
    file.write_text(json.dumps(_decision(**decision)), encoding="utf-8")
    return _call(capsys, root, "checkin", "record", "--file", str(file),
                 "--request-id", str(uuid4()))["data"]["checkin_id"]


def _three_decisions(capsys, root, tmp_path) -> dict:
    """A dispatch with its task, an ask with two items held back, and a check-in that did nothing."""
    made = {"dispatch": _recorded(capsys, root, tmp_path, action="dispatch", project_key="example",
                                  rationale="The sprint task is ready.",
                                  **{"raise": {"decided": False, "reason": "Nothing needs a person yet.",
                                               "held": []}})}
    admitted = _call(capsys, root, "task", "admit", "--title", "Selected work", "--request-id", str(uuid4()))["data"]
    _call(capsys, root, "task", "assign", admitted["task_id"], "--bot", "worker",
          "--checkin", made["dispatch"], "--request-id", str(uuid4()))
    made["task"] = admitted["task_id"]
    made["ask"] = _recorded(capsys, root, tmp_path, action="ask", project_key="example",
                            rationale="Two designs fit.\nOnly the operator can choose.",
                            **{"raise": {"decided": True, "reason": "The choice changes what gets built.",
                                         "held": ["Two small fixes, for the next message.", "One\nmore."]}})
    made["nothing"] = _recorded(capsys, root, tmp_path)
    return made


def _rows(capsys, root) -> dict:
    """Each decision's row under --json, by its ref, with its time as `task list` writes one."""
    from claudlobby.commands.task_read import _recorded_clock

    clock = _recorded_clock()
    items = _call(capsys, root, "checkin", "list")["data"]["items"]
    return {row["checkin_ref"].split("checkin:", 1)[1]: (row["actor"], clock(row["occurred_at"])) for row in items}


def test_checkin_list_as_text_gives_each_decision_its_time_project_and_task(active, capsys, tmp_path):  # noqa: F811
    from claudlobby.commands.task_read import _recorded_clock

    root, _release = active
    made = _three_decisions(capsys, root, tmp_path)
    stream = _call(capsys, root, "workstream", "open", "Human signoff", "--request-id",
                   str(uuid4()))["data"]["workstream_ids"][0]
    _call(capsys, root, "workstream", "block", stream, "--on", "human:reviewer",
          "--note", "Awaiting\nsignoff", "--request-id", str(uuid4()))
    rows = _rows(capsys, root)
    since = _call(capsys, root, "checkin", "list")["data"]["current_workstream_waits"][0]["blocked_at"]

    def line(key, action, project, task):
        actor, at = rows[made[key]]
        return f"{made[key]}\t{actor}\t{action}\t{at}\t{project}\t{task}"

    wait = f"workstream wait {stream}\ton=human:reviewer\tsince {_recorded_clock()(since)}\tnote=Awaiting\\nsignoff"
    assert _text(capsys, root, "checkin", "list") == [
        line("nothing", "nothing", "—", "—"), line("ask", "ask", "example", "—"),
        line("dispatch", "dispatch", "example", made["task"]), wait]


def test_checkin_show_as_text_gives_the_reason_and_what_was_held_back(active, capsys, tmp_path):  # noqa: F811
    root, _release = active
    made = _three_decisions(capsys, root, tmp_path)
    rows = _rows(capsys, root)
    actor, at = rows[made["ask"]]
    assert _text(capsys, root, "checkin", "show", made["ask"]) == [
        f"{made['ask']}\t{actor}\task",
        f"when: {at}\tproject: example\ttask: —",
        "reason: Two designs fit.\\nOnly the operator can choose.",
        "why ask: The choice changes what gets built.",
        "held back: Two small fixes, for the next message.",
        "held back: One\\nmore."]
    actor, at = rows[made["dispatch"]]
    assert _text(capsys, root, "checkin", "show", made["dispatch"]) == [
        f"{made['dispatch']}\t{actor}\tdispatch",
        f"when: {at}\tproject: example\ttask: {made['task']} (assigned)",
        "reason: The sprint task is ready.",
        "why not ask: Nothing needs a person yet."]


def test_checkin_show_as_text_says_how_a_task_stands_after_it_was_handed_on(active, capsys, tmp_path, monkeypatch):  # noqa: F811
    root, release = active
    made = _three_decisions(capsys, root, tmp_path)

    def stands() -> str:
        return _text(capsys, root, "checkin", "show", made["dispatch"])[1].split("\t")[2]

    handed = _call(capsys, root, "task", "reassign", made["task"], "--bot", "manager",
                   "--reason", "Handed on.", "--request-id", str(uuid4()))["data"]
    assert stands() == f"task: {made['task']} (assigned)"
    with monkeypatch.context() as generated:
        for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_NAME": "example",
                           "BOT_ID": "manager", "CLAUDLOBBY_INSTALLATION": str(release.directory)}.items():
            generated.setenv(key, value)
        _call(capsys, root, "assignment", "accept", handed["assignment_id"], "--request-id", str(uuid4()))
        # 5: the completion is recorded and no session of a manager hears of it. The next read is the proof.
        assert main(["--root", str(root), "--json", "assignment", "complete", handed["assignment_id"],
                     "--summary", "Done.", "--request-id", str(uuid4())]) in (0, 5)
        capsys.readouterr()
    assert stands() == f"task: {made['task']} (completed)"

def test_checkin_as_text_says_that_a_record_cant_be_read(active, capsys):  # noqa: F811
    from claudlobby.commands.task_read import _recorded_clock
    from claudlobby.plane.emit_api import emit_batch

    root, _release = active
    checkin_id, at = "ck_" + "d" * 32, datetime.now(timezone.utc).isoformat()
    emit_batch(root, [{"event_type": "system", "emitter": "checkin-record", "fleet": "example",
                       "source_ref": f"checkin:{checkin_id}", "occurred_at": at,
                       "payload": {"event": "checkin_decision", "subject_kind": "actor",
                                   "subject": "bot:example/manager"}}])
    shown_at = _recorded_clock()(_call(capsys, root, "checkin", "list")["data"]["items"][0]["occurred_at"])
    assert _text(capsys, root, "checkin", "list") == [f"-\tbot:example/manager\tunknown\t{shown_at}\t—\t—"]
    assert _text(capsys, root, "checkin", "show", checkin_id) == [
        f"{checkin_id}\tbot:example/manager\tunknown",
        f"when: {shown_at}\tproject: —\ttask: —",
        "No reason is recorded: this decision's record can't be read."]


def test_checkin_list_as_text_names_every_filter_when_nothing_matches(active, capsys):  # noqa: F811
    root, _release = active
    for flags, named in (((), "--since 7d"),
                         (("--bot", "worker", "--raised"), "--bot worker --since 7d --raised"),
                         (("--since", "24h", "--limit", "3"), "--since 24h"),
                         (("--last",), "--last")):
        assert _text(capsys, root, "checkin", "list", *flags) == [
            f"No check-in in fleet example matches {named}."], flags
    assert _text(capsys, root, "checkin", "list", "--summary") == [
        "0 check-ins; 0 raised; 0 unreadable records"]


def test_checkin_reads_still_answer_a_record_with_values_of_another_kind(active, capsys):  # noqa: F811
    """`record` refuses such values, but the reads answered them, so they still have to."""
    from claudlobby.plane.emit_api import emit_batch

    root, _release = active
    checkin_id = "ck_" + "e" * 32
    emit_batch(root, [{"event_type": "system", "emitter": "checkin-record", "fleet": "example",
                       "source_ref": f"checkin:{checkin_id}", "occurred_at": datetime.now(timezone.utc).isoformat(),
                       "payload": {"event": "checkin_decision", "subject_kind": "actor",
                                   "subject": "bot:example/manager",
                                   "data": {"checkin_id": checkin_id, "action": 5, "project_key": ["a"],
                                            "rationale": 7, "raise": {"decided": False, "held": "one"}}}}])
    for argv in (("checkin", "list"), ("checkin", "show", checkin_id)):
        _call(capsys, root, *argv)
    assert _text(capsys, root, "checkin", "list")[0].split("\t")[2::2] == ["5", "['a']"]
    assert _text(capsys, root, "checkin", "show", checkin_id)[2:] == ["reason: 7", "why not ask: "]

    broken = "ck_" + "f" * 32
    emit_batch(root, [{"event_type": "system", "emitter": "checkin-record", "fleet": "example",
                       "source_ref": f"checkin:{broken}", "occurred_at": datetime.now(timezone.utc).isoformat(),
                       "payload": {"event": "checkin_decision", "subject_kind": "actor",
                                   "subject": "bot:example/two\nnames",
                                   "data": {"checkin_id": "two\nids", "action": "no\nthing", "project_key": "a\nb",
                                            "rationale": "why\nso", "raise": {"decided": False, "reason": "a\nday",
                                                                              "held": ["one\nmore"]}}}}])
    newest = _text(capsys, root, "checkin", "list")[0].split("\t")
    assert newest[:3] + newest[4:] == ["two\\nids", "bot:example/two\\nnames", "no\\nthing", "a\\nb", "—"]
    first, second, *rest = _text(capsys, root, "checkin", "show", broken)
    assert first == "two\\nids\tbot:example/two\\nnames\tno\\nthing"
    assert second.split("\t")[1:] == ["project: a\\nb", "task: —"]
    assert rest == ["reason: why\\nso", "why not ask: a\\nday", "held back: one\\nmore"]
