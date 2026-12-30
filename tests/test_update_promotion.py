"""Git promotion compares the approval with the render it is about to freeze."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby import git_update
from claudlobby.git_update import UpdateError, UpdateStore, read_update, start_addition
from tests.no_team_start import Case
from tests.test_update_operation import (
    SETTINGS, _as_the_script_runs, _fail_once, _reads_the_levels, _recorded_source, _refused_without_settings,
)


def _review(directory, record, **changes):
    approval = {
        "purpose": "approve-git-render-v1",
        "request_id": record["request_id"],
        "before": record["before"],
        "target": record["target"],
        "lock_sha256": record["dependencies"]["target"],
        "render": record["candidate_render"],
        "canary_inputs_sha256": "a" * 64,
        "canary_evidence_sha256": "b" * 64,
    }
    approval.update(changes)
    path = directory / "decision.json"
    path.write_text(json.dumps(approval))
    path.chmod(0o600)
    return approval


def _decline(directory, record):
    decision = {"purpose": "decline-git-render-v1", "request_id": record["request_id"],
                "target": record["target"], "render": record["candidate_render"]}
    path = directory / "decision.json"
    path.write_text(json.dumps(decision))
    path.chmod(0o600)
    return path, decision


def _start(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    case.start()
    _reads_the_levels(monkeypatch)
    target, _ = _recorded_source(case, tmp_path)
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    return case, target, directory


def test_a_different_render_under_the_original_request_needs_new_approval(tmp_path, monkeypatch):
    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="candidate removes native consumers"):
        _as_the_script_runs(case, monkeypatch, "apply", target, without=SETTINGS)
    original = read_update(case.installation)
    _review(directory, original)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "continue")
    changed = read_update(case.installation)
    assert original["request_id"] == changed["request_id"] and original["target"] == changed["target"] == target
    assert changed["candidate_render"] != original["candidate_render"]
    assert changed["phase"] == "prepare" and not changed["finalized"] and not changed["maintenance"]
    assert "consumers" not in changed and "job_dispatch" not in changed and case.installation.preflight() == case.target
    rc, held = _as_the_script_runs(case, monkeypatch, "status", "--full")
    assert rc == 0 and held["update"]["awaiting_review"] == changed["candidate_render"]
    approved = _review(directory, changed)
    case.trace.clear()
    rc, reply = _as_the_script_runs(case, monkeypatch, "continue")
    assert rc == 0 and reply["job"] == {"dispatch": "started"} and "render" not in case.trace
    assert reply["update"]["config_fingerprint"] == changed["candidate_render"]
    assert "promotion" not in reply["update"]
    rc, status = _as_the_script_runs(case, monkeypatch, "status", "--full")
    assert rc == 0 and status["update"]["promotion"] == approved
    # Final consent survives replacement or removal of the operator file.
    _review(directory, changed, canary_evidence_sha256="f" * 64)
    _fail_once(monkeypatch, "git")
    with pytest.raises(RuntimeError, match="fixture job failure"):
        case.run_job()
    assert read_update(case.installation)["maintenance"]
    directory.rename(directory.with_name("aside"))
    rc, resumed = _as_the_script_runs(case, monkeypatch, "continue", "--expected-request", original["request_id"])
    assert rc == 0 and resumed["job"]["dispatch"] == "started"
    assert case.run_job()["phase"] == "done" and case.installation.preflight() == target
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    assert read_update(case.installation)["promotion"] is None


@pytest.mark.every_push(reason="it guards that nothing starts without its approval")
def test_missing_or_unrelated_approval_never_dispatches(tmp_path, monkeypatch):
    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    held = read_update(case.installation)
    assert held["promotion"] is None
    for field, value in [
        ("request_id", "another"), ("before", "a" * 40), ("target", "b" * 40),
        ("lock_sha256", "c" * 64), ("render", "d" * 64),
        ("canary_inputs_sha256", ""), ("canary_evidence_sha256", False),
        ("unknown", True), ("purpose", "unreviewed"),
    ]:
        _review(directory, held, **{field: value})
        with UpdateStore(case.installation) as store, pytest.raises(UpdateError, match="canary approval"):
            store.finalize_prepare(config_fingerprint=held["candidate_render"], scope={})
        held = read_update(case.installation)
        assert not held["finalized"] and "job_dispatch" not in held
    _review(directory, held)
    (directory / "decision.json").chmod(0o644)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "continue")
    directory.rename(directory.with_name("aside"))
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "continue")
    with UpdateStore(case.installation) as store:
        record = store.load()
        del record["promotion"]
        with pytest.raises(UpdateError, match="invalid or unsupported"):
            store.save(record)
        del record["awaiting_review"]
        with pytest.raises(UpdateError, match="promotion"):
            store.save(record)


def test_an_addition_cannot_open_a_request_it_will_clear_before_review(tmp_path, monkeypatch):
    case, _, _ = _start(tmp_path, monkeypatch)
    original = read_update(case.installation)
    path = case.root / "local/team/fleet.yaml"
    with pytest.raises(UpdateError, match="first-team addition.*canary approval"):
        start_addition(case.installation, files={path: b"unused"}, previous_config="unused", settings=None)
    assert not path.exists() and read_update(case.installation) == original


@pytest.mark.parametrize("during_inventory", [False, True])
def test_review_survives_a_transient_preflight_error_but_never_changed_inputs(tmp_path, monkeypatch, during_inventory):
    from claudlobby import update_operation
    from claudlobby.config_plan import ConfigInputChanged

    case, _, original = _refused_without_settings(tmp_path, monkeypatch)
    _reads_the_levels(monkeypatch)
    assert "promotion" not in original
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "continue")
    waiting = read_update(case.installation)
    assert waiting["request_id"] == original["request_id"] and waiting["promotion"] is None
    _review(directory, waiting)

    def unavailable(*_, **kwargs):
        raise UpdateError("inventory unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "freeze_service_intent", unavailable)
        with pytest.raises(UpdateError, match="inventory unavailable"):
            _as_the_script_runs(case, monkeypatch, "continue")
    assert read_update(case.installation)["awaiting_review"] == waiting["candidate_render"]
    edited = case.settings.read_text() + "\n# changed since review\n"
    freeze = update_operation.freeze_service_intent

    def edit(*args, **kwargs):
        rows = freeze(*args, **kwargs)
        case.settings.write_text(edited)
        return rows

    with monkeypatch.context() as patch:
        if during_inventory:
            patch.setattr(update_operation, "freeze_service_intent", edit)
        else:
            (directory / "decision.json").unlink()
            case.settings.write_text(edited)
        with pytest.raises(ConfigInputChanged):
            _as_the_script_runs(case, monkeypatch, "continue")
    blocked = read_update(case.installation)
    assert not blocked["finalized"] and "awaiting_review" not in blocked and "job_dispatch" not in blocked
    assert case.settings.read_text() == edited
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "continue")
    latest = read_update(case.installation)
    assert latest["candidate_render"] != waiting["candidate_render"]
    assert latest["request_id"] == waiting["request_id"] and "job_dispatch" not in latest


@pytest.mark.parametrize("late", [False, True])
def test_an_operator_can_decline_a_held_render_and_prepare_another_request(tmp_path, monkeypatch, late):
    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    first = read_update(case.installation)
    path, decision = _decline(directory, first)
    if late:
        replacement = directory / "decline"
        path.rename(replacement)
        _review(directory, first)
        verify = UpdateStore.verify_dependencies

        def withdraw(store):
            result = verify(store)
            if replacement.exists():
                replacement.replace(path)
            return result

        monkeypatch.setattr(UpdateStore, "verify_dependencies", withdraw)

    def interrupted(*_):
        raise RuntimeError("fixture interrupted retirement")

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_retire_candidate_render", interrupted)
        with pytest.raises(RuntimeError, match="fixture interrupted"):
            _as_the_script_runs(case, monkeypatch, "continue")
    path.unlink()
    with pytest.raises(UpdateError, match="operator declined"):
        _as_the_script_runs(case, monkeypatch, "continue")
    refused = read_update(case.installation)
    assert refused["phase"] == "done" and not refused["config_committed"] and refused["candidate_cleaned"]
    assert "candidate_render" not in refused and "job_dispatch" not in refused
    assert json.loads(git_update.browser_status(refused))["update"]["stage_error"] == {"stage": "prepare"}
    assert "declined" in refused["stage_error"]["detail"]
    assert refused["declined_render"] == decision["render"] and case.installation.preflight() == case.target
    case.trace.clear()
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", case.target)
    assert "retire-render" not in case.trace
    assert read_update(case.installation)["request_id"] != first["request_id"]


@pytest.mark.parametrize("changed", ["selection", "tracked input", "new declaration", "late declaration"])
def test_review_rechecks_which_policy_and_fleets_would_be_read(tmp_path, monkeypatch, changed):
    from claudlobby.config_plan import ConfigInputChanged

    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    held = read_update(case.installation)
    _review(directory, held)
    if changed == "tracked input":
        from claudlobby import config
        from claudlobby.config_plan import read_rendered
        other = case.home / ".gitconfig"
        assert str(other) in read_rendered(case.root, held["candidate_render"]).inputs
        monkeypatch.setattr(config, "host_override_path", lambda: other)
    if changed in {"new declaration", "late declaration"}:
        path = case.root / "local/new-team/fleet.yaml"
        path.parent.mkdir(parents=True)
        if changed == "new declaration":
            path.write_text("name: new-team\n")
        else:
            compare = git_update._changed_switches
            calls = 0

            def declare(*args, **kwargs):
                nonlocal calls
                result = compare(*args, **kwargs)
                calls += 1
                if calls == 2:  # The first comparison decides whether to reuse the held render.
                    path.write_text("name: new-team\n")
                return result

            monkeypatch.setattr(git_update, "_changed_switches", declare)
        with pytest.raises(ConfigInputChanged, match="fleet declarations"):
            _as_the_script_runs(case, monkeypatch, "continue")
        assert "awaiting_review" not in read_update(case.installation)
    else:
        with pytest.raises(UpdateError, match="original host policy"):
            _as_the_script_runs(case, monkeypatch, "continue", without=SETTINGS if changed == "selection" else ())
        assert read_update(case.installation)["awaiting_review"] == held["candidate_render"]
    record = read_update(case.installation)
    assert record["phase"] == "prepare" and not record["finalized"] and "job_dispatch" not in record
    if changed == "selection":
        _as_the_script_runs(case, monkeypatch, "continue")
        assert git_update.healthy_done(case.run_job())


def test_a_changed_dependency_input_still_allows_declining_the_pending_proposal(tmp_path, monkeypatch):
    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    held = read_update(case.installation)
    _review(directory, held)
    (case.root / "state/update-work/dependencies-target.lock").write_bytes(b"changed while waiting")
    with pytest.raises(UpdateError, match="frozen dependency input changed"):
        _as_the_script_runs(case, monkeypatch, "continue")
    record = read_update(case.installation)
    assert not record["finalized"] and record["awaiting_review"] == held["candidate_render"]
    _decline(directory, held)
    with pytest.raises(UpdateError, match="operator declined"):
        _as_the_script_runs(case, monkeypatch, "continue")
    assert "job_dispatch" not in read_update(case.installation)


def test_approval_wait_names_the_render_in_the_stable_updater(tmp_path, monkeypatch):
    application_stage = git_update._application_stage
    case, target, directory = _start(tmp_path, monkeypatch)
    with pytest.raises(UpdateError, match="canary approval"):
        _as_the_script_runs(case, monkeypatch, "apply", target)
    with UpdateStore(case.installation) as store:
        held = store.load()["awaiting_review"]
        for cause in ("missing decision", "inventory unavailable"):
            if cause == "inventory unavailable":
                _review(directory, store.load())
            monkeypatch.setattr(git_update, "_run_stage", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", cause))
            with pytest.raises(UpdateError, match=f"prepare refused while render {held} is held for canary review"):
                application_stage(store, "prepare", python=Path(sys.executable).resolve())
            assert store.load()["stage_error"] == {"stage": "prepare", "detail": cause}

    def interrupted(*_):
        raise RuntimeError("fixture interrupted before dispatch")

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_dispatch_locked", interrupted)
        with pytest.raises(RuntimeError, match="fixture interrupted"):
            _as_the_script_runs(case, monkeypatch, "continue")
    prepared = read_update(case.installation)
    assert prepared["phase"] == "quiesce" and "stage_error" not in prepared
    _as_the_script_runs(case, monkeypatch, "continue")
    assert git_update.healthy_done(case.run_job())


def test_cannot_enroll_before_first_install(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch, owner="on", home=tmp_path / "account")
    (case.root / "state/canary-promotion").mkdir(mode=0o700)
    with pytest.raises(UpdateError, match="finish initial installation"):
        case.start()
    assert read_update(case.installation) is None


def _enrolled_team(tmp_path, monkeypatch):
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    return case, directory


def test_authored_edit_after_consent_can_close_before_dispatch(tmp_path, monkeypatch):
    from claudlobby import update_operation
    from claudlobby.config_plan import ConfigInputChanged

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    target, runs = case.add_target(), list(case.dispatches)
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target)
    held = read_update(case.installation)
    _review(directory, held)
    edited = case.settings.read_text() + "\n# new draft\n"
    prepare = update_operation.prepare_publication

    def edit(rendered, store):
        assert store.load()["finalized"]
        case.settings.write_text(edited)
        try:
            prepare(rendered, store)
        except ConfigInputChanged as exc:
            # The stable updater sees a refused application stage.
            raise UpdateError(str(exc)) from exc

    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "prepare_publication", edit)
        with pytest.raises(UpdateError, match="update was closed"):
            git_update.apply_or_continue(case.installation)
    assert case.settings.read_text() == edited and case.dispatches == runs
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target)
    assert read_update(case.installation)["request_id"] != held["request_id"]


def test_held_team_keeps_running_until_the_same_render_is_approved(tmp_path, monkeypatch):
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    target = case.add_target()
    bots = {f"com.claudlobby.web-app.{name}.service" for name in ("lead", "engineer", "reviewer")}
    assert all(case.native.states[name].endswith(" active") for name in bots)
    dispatches = list(case.dispatches)
    case.native.calls.clear()
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target)
    held = read_update(case.installation)
    assert held["awaiting_review"] == held["candidate_render"]
    with pytest.raises(UpdateError, match="continue the existing frozen target"):
        git_update.apply_or_continue(case.installation, target=held["before"])
    assert read_update(case.installation)["request_id"] == held["request_id"]
    assert not held["maintenance"] and case.dispatches == dispatches
    assert not any(name == "svc_activation_pause" for name, _ in case.native.calls)
    assert all(case.native.states[name].endswith(" active") for name in bots)
    decision = _review(directory, held)
    case.trace.clear()
    finalize = UpdateStore.finalize_prepare

    def stop_after_consent(store, **kwargs):
        finalize(store, **kwargs)
        raise RuntimeError("stopped before recording consumers")

    with monkeypatch.context() as patch:
        patch.setattr(UpdateStore, "finalize_prepare", stop_after_consent)
        with pytest.raises(RuntimeError, match="stopped before recording consumers"):
            git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    frozen = read_update(case.installation)
    assert frozen["finalized"] and frozen["promotion"] == decision and "consumers" not in frozen
    assert case.dispatches == dispatches and not frozen["maintenance"]
    (directory / "decision.json").unlink()
    result = git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    assert result["job"] == {"dispatch": "started"} and "render" not in case.trace
    done = case.run_job()
    assert git_update.healthy_done(done) and done["config_fingerprint"] == held["awaiting_review"]
    assert bots <= done["consumers"].keys() and all(case.native.states[name].endswith(" active") for name in bots)


@pytest.mark.parametrize("decision", ["approve", "decline", "changed"])
def test_mission_edit_waits_for_render_review(tmp_path, monkeypatch, decision):
    from claudlobby.mission_edit import mission_status, preview_mission, read_mission, recompose_mission

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    package = case.package(case.target)
    original = read_mission(package, "web-app")["mission"]
    mission = "Review the sample results"
    preview = preview_mission(package, "web-app", mission)
    request = preview["request_id"]
    with pytest.raises(UpdateError, match="canary approval"):
        recompose_mission(package, "web-app", mission, request, preview["review"])
    held = read_update(case.installation)
    assert held["request_id"] == request and held["awaiting_review"] == held["candidate_render"]
    assert read_mission(package, "web-app")["mission"] == original and request not in case.dispatches
    if decision == "changed":
        from tests.test_config_staging import _env

        _review(directory, held)
        _env(case.root / "local/web-app/.env", "SESSION_EXPORT_ENABLED=1")
        with pytest.raises(git_update.MissionConflict):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
    elif decision == "approve":
        _review(directory, held)
        git_update.apply_or_continue(case.installation, expected_request_id=request)
        assert git_update.healthy_done(case.run_job())
    else:
        _decline(directory, held)
        with pytest.raises(UpdateError, match="operator declined"):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
    approve = decision == "approve"
    receipt = mission_status(package, "web-app", request)
    assert receipt["phase"] == ("done" if approve else "refused")
    assert receipt["config_committed"] is approve
    assert read_mission(package, "web-app")["mission"] == (mission if approve else original)
    assert case.dispatches.count(request) == int(approve)


@pytest.mark.parametrize("when", ["before", "unavailable", "during", "files"])
def test_switch_withdrawn_during_review_needs_new_consent(tmp_path, monkeypatch, when):
    from tests.test_config_staging import _env
    from tests.test_update_operation import _recorded_switches, _switched_team

    case, level = _switched_team(tmp_path, monkeypatch, "SESSION_EXPORT_ENABLED=1")
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    runs = list(case.dispatches)
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=case.add_target())
    held = read_update(case.installation)
    _review(directory, held)
    if when == "unavailable":
        def unavailable(*args, **kwargs):
            raise OSError("comparison unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(git_update, "_changed_switches", unavailable)
            with pytest.raises(UpdateError, match="switch"):
                git_update.apply_or_continue(case.installation)
        assert read_update(case.installation)["awaiting_review"] == held["candidate_render"]
    if when in {"during", "files"}:
        from claudlobby import update_operation
        from claudlobby.config_plan import RenderedConfiguration

        owner, method = ((update_operation, "freeze_service_intent") if when == "during"
                         else (RenderedConfiguration, "check_inputs"))
        check = getattr(owner, method)
        remaining = 1 if when == "during" else 2  # Before inventory, then again just before consent.

        def withdraw(*args, **kwargs):
            nonlocal remaining
            result = check(*args, **kwargs)
            remaining -= 1
            if not remaining:
                _env(level, "SESSION_EXPORT_ENABLED=0")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(owner, method, withdraw)
            with pytest.raises(UpdateError, match="switch"):
                git_update.apply_or_continue(case.installation)
        assert not read_update(case.installation)["finalized"]
    else:
        _env(level, "SESSION_EXPORT_ENABLED=0")
    assert case.dispatches == runs
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation)
    changed = read_update(case.installation)
    assert changed["request_id"] == held["request_id"] and changed["awaiting_review"] != held["awaiting_review"]
    assert not changed["finalized"] and case.dispatches == runs
    _review(directory, changed)
    # The value of a key is not part of a switch decision.
    level.write_text(level.read_text() + "EXAMPLE_OTHER=sample\n")
    approved = git_update.apply_or_continue(case.installation)["update"]
    assert approved["config_fingerprint"] == changed["awaiting_review"]
    assert _recorded_switches(case, approved)["fleets"]["web-app"]["SESSION_EXPORT_ENABLED"] == "0"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
def test_unreadable_bot_level_during_review_keeps_the_team_running(tmp_path, monkeypatch):
    from claudlobby.config_plan import LevelUnopened
    from tests.test_config_staging import _env
    from tests.test_update_operation import _switched_team

    case, _ = _switched_team(tmp_path, monkeypatch)
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    bot = _env(case.root / "local/web-app/runtime/bots/engineer/.env")
    runs, states = list(case.dispatches), dict(case.native.states)
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=case.add_target())
    held = read_update(case.installation)
    _review(directory, held)
    bot.chmod(0)
    try:
        with pytest.raises(LevelUnopened, match="cannot be opened"):
            git_update.apply_or_continue(case.installation)
    finally:
        bot.chmod(0o600)
    blocked = read_update(case.installation)
    assert blocked["request_id"] == held["request_id"] and not blocked["finalized"]
    assert case.native.states == states and case.dispatches == runs


@pytest.mark.parametrize("separator", [" ", "\t"])
def test_software_refuses_bot_account_override_before_dispatch(tmp_path, monkeypatch, separator):
    from claudlobby.config_plan import ConfigInputChanged

    case, _ = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    target = case.add_target()
    level = case.root / "local/web-app/runtime/bots/engineer/.env"
    level.write_text(f"export{separator}CLAUDE_CONFIG_DIR='another'\n")
    runs, states = list(case.dispatches), dict(case.native.states)
    with pytest.raises(ConfigInputChanged, match="CLAUDE_CONFIG_DIR"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    assert case.dispatches == runs and case.native.states == states
    assert not read_update(case.installation)["maintenance"]


def _timer_during_review(monkeypatch):
    # The same timer can finish a run while a person reads the preview.
    from claudlobby import update_operation
    inventory = update_operation.freeze_service_intent
    pid = [21]

    def after_tick(*args, **kwargs):
        rows = inventory(*args, **kwargs)
        job = next(r for r in rows if r["scheduled"] and r["manager"] == "Linux")
        command = "{ path=/bin/job ; argv[]=/bin/job pulse ; ignore_errors=no"
        command += f" ; start_time=[09:00] ; stop_time=[09:01] ; pid={pid[0]} ; code=exited ; status=0 }}"
        activity = "activating" if pid[0] == 21 else "inactive"
        job["saved_native"] = job["saved_native"].rsplit(" ", 1)[0] + " " + activity
        job["properties"] = [p for p in job["properties"] if p[0] not in ("ExecStart", "ActiveState")]
        job["properties"].extend([("ExecStart", command), ("ActiveState", activity)])
        return rows

    monkeypatch.setattr(update_operation, "freeze_service_intent", after_tick)
    return pid


def test_first_upgrade_binds_the_reviewed_source_at_fetch_and_reservation(tmp_path, monkeypatch):
    case, _ = _enrolled_team(tmp_path, monkeypatch)
    _, receipt = _recorded_source(case, tmp_path)
    install, target = case.installation, case.add_target()
    previous, runs = read_update(install), list(case.dispatches)
    expected = git_update._source_receipt(install)
    # The same revision prepared from a branch is a different selection.
    changed = dict(json.loads(receipt), ref="main")
    (install.directory / "preparation.json").write_text(json.dumps(changed))
    assert git_update.prepared_source(install) == changed
    with pytest.raises(git_update.SourceChanged):
        git_update._fetch_prepared_target(install, target, expected_source=expected)
    with UpdateStore(install) as store, pytest.raises(git_update.SourceChanged):
        git_update._prepare_update_locked(store, target=target, update_intent="software", expected_source=expected)
    assert read_update(install) == previous and case.dispatches == runs


def test_software_keeps_pending_declarations_through_review(tmp_path, monkeypatch, capsys):
    from claudlobby.active_config import read_current_config

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    target = case.add_target()
    old = read_current_config(case.root, installation=case.installation)
    manifest = Path(old["fleets"]["web-app"]["manifest"])
    import yaml
    authored = yaml.safe_load(manifest.read_bytes())
    bots = authored["fleet"]["bots"]
    bots["engineer"]["model"] = "haiku"
    bots["lead"]["guardrails"] = ["no-push-main"]
    pending = yaml.safe_dump(authored).encode()
    manifest.write_bytes(pending)
    runs = list(case.dispatches)
    pid = _timer_during_review(monkeypatch)
    case.trace.clear()
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    held = read_update(case.installation)
    pid[0] = 22
    assert held["publication_basis"]["publication"] == old["fingerprint"]
    assert held["update_intent"] == "software" and "connectors" not in case.trace
    code, result = _settings_command(case, monkeypatch, capsys, "update")
    assert code == 6 and result["reason"] == "canary_required" and result["request_id"] == held["request_id"]
    assert case.dispatches == runs and not held["maintenance"]
    with pytest.raises(UpdateError, match="original request"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    assert read_update(case.installation) == held
    _review(directory, held)
    with pytest.raises(UpdateError, match="canary approval differs"):
        git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    decision = _review(directory, held, effects=held["review_effects"])
    git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    (directory / "decision.json").unlink()
    assert case.dispatches == runs + [held["request_id"]]
    done = case.run_job()
    assert done["promotion"] == decision and git_update.healthy_done(done)
    active = read_current_config(case.root, installation=case.installation)
    assert active["revision"] == target and active["fleets"] == old["fleets"]
    assert manifest.read_bytes() == pending


def test_first_upgrade_closes_an_interrupted_worktree_add(tmp_path, monkeypatch, capsys):
    case, _ = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    previous, runs = read_update(case.installation), list(case.dispatches)
    target = case.add_target()
    real = git_update._git

    def interrupt(installation, *args, **options):
        if args[:2] == ("worktree", "add"):
            real(installation, "worktree", "add", "--no-checkout", *args[2:])
            real(installation, "worktree", "lock", "--reason", "initializing", args[3])
            raise KeyboardInterrupt
        return real(installation, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_git", interrupt)
        with pytest.raises(KeyboardInterrupt):
            git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    held = read_update(case.installation)
    monkeypatch.setattr(git_update, "_FIRST_UPGRADE_PREDECESSOR", held["before"])
    source = Path(held["candidate_source"])
    assert not held.get("candidate_python") and (source / ".git").is_file()
    note = source / "keep"
    note.write_text("do not discard")
    with pytest.raises(UpdateError):
        git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    restored = read_update(case.installation)
    assert restored["request_id"] == previous["request_id"]
    assert restored["candidate_config"] == previous["candidate_config"]
    assert "unfinished checkout" in capsys.readouterr().err
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    assert read_update(case.installation)["request_id"] != held["request_id"]
    assert note.read_text() == "do not discard" and case.dispatches == runs


@pytest.mark.parametrize("approved", [False, True])
def test_first_upgrade_can_finish_closing_after_checkout_removal(tmp_path, monkeypatch, approved):
    from claudlobby import update_operation

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    previous, runs = read_update(case.installation), list(case.dispatches)
    target = case.add_target()
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    held = read_update(case.installation)
    monkeypatch.setattr(git_update, "_FIRST_UPGRADE_PREDECESSOR", held["before"])
    source = Path(held["candidate_source"])
    with monkeypatch.context() as patch:
        if approved:
            def refuse(rendered, store):
                assert store.load()["promotion"] == approval
                raise UpdateError("publication changed after approval")
            approval = _review(directory, held, effects=held["review_effects"])
            patch.setattr(update_operation, "prepare_publication", refuse)
        else:
            _decline(directory, held)

        def before_removal(store, record):
            assert source.exists() and not (store.work / "render").exists()
            raise KeyboardInterrupt
        patch.setattr(git_update, "_discard_candidate_checkout", before_removal)
        with pytest.raises(KeyboardInterrupt):
            git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])
    with UpdateStore(case.installation) as store:
        assert git_update.closing_update(store, store.load())["refused"]
        foreign = source / "local-note"
        with (case.installation.source / ".git/info/exclude").open("a") as out:
            out.write("\nlocal-note\n")
        foreign.write_text("keep")
        with pytest.raises(UpdateError, match="checkout has changed"):
            git_update.close_untouched_update(store)
        assert foreign.read_text() == "keep"
        foreign.unlink()

        # The render is already gone. A new link must not turn into a dangling
        # declaration when a clean checkout is retired on the next attempt.
        manifest = Path(previous["candidate_config"]["fleets"]["web-app"]["manifest"])
        authored = manifest.rename(manifest.with_name("authored.yaml"))
        tracked = source / "templates/candidate.txt"
        manifest.symlink_to(tracked)
        with pytest.raises(UpdateError, match="linked declaration depends"):
            git_update.close_untouched_update(store)
        assert manifest.read_bytes() == tracked.read_bytes() and case.dispatches == runs
        manifest.unlink()
        authored.rename(manifest)

        def after_removal(store, request_id):
            assert request_id == held["request_id"] and not source.exists()
            raise KeyboardInterrupt
        with monkeypatch.context() as patch:
            patch.setattr(git_update, "_put_back_replaced", after_removal)
            with pytest.raises(KeyboardInterrupt):
                git_update.close_untouched_update(store)
        # The reader is gone, so even trying to enter the retirement stage is a failure.
        monkeypatch.setattr(git_update, "_application_stage", lambda *a: pytest.fail("retiring twice"))
        restored = git_update.close_untouched_update(store)
    assert restored["request_id"] == previous["request_id"] and restored["candidate_config"] == previous["candidate_config"]
    assert not git_update._stage_owns(restored, "prepare")
    assert case.dispatches == runs


@pytest.mark.parametrize("interrupted,website,notice_on,notice_cut", [
    (False, False, False, None), (True, False, False, None), (True, True, True, None),
    (True, True, False, "unfinished"), (True, True, True, "entered"),
])
def test_first_upgrade_closes_a_decline_during_native_wait(
        tmp_path, monkeypatch, interrupted, website, notice_on, notice_cut):
    import runpy
    from claudlobby import update_operation
    from tests import no_team_start

    if not notice_on:
        monkeypatch.setattr(no_team_start, "OWNER_ON", no_team_start.OWNER_ON +
                            "    update-restart-notice:\n      enroll: false\n")
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    previous = read_update(case.installation)
    assert previous["restart_notice"]["on"] is notice_on
    if website:
        # Start with the translated publication the installer saves before requesting review.
        from claudlobby import config, config_staging, update_entry

        with UpdateStore(case.installation) as store:
            rec = store.load()
            if notice_cut:
                # A previous notice-only recovery says nothing about the next failed worker.
                rec["notice_reconciled"] = {"prior": "failed: interrupted", "at": git_update._epoch()}
                if notice_cut == "entered":
                    rec["job_dispatch"]["state"] = "entered"
                    rec.pop("job_outcome")
                    rec["runner_progress"].pop("outcome")
                else:
                    rec["job_outcome"]["result"] = notice_cut
                    rec["runner_progress"]["outcome"] = rec["job_outcome"]
            basis = config_staging._publication_basis(
                case.installation, rec["candidate_config"], rec, restart_notice_enrolled=notice_on, package=case.native.package)
            disk = config._load_system_defaults()["host"]["jobs"]["disk-monitor"]
            timing = {key: value for key, value in disk.items() if key in config._HOST_JOB_TIMING_FIELDS}
            rec["retired_basis"] = dict(basis, resources={}, host_defaults={"disk-monitor": timing})
            update_entry._retire_render(store, rec, rec["config_fingerprint"], "completed")
    target = case.add_target()

    def dispatch():
        with pytest.raises(UpdateError, match="canary approval"):
            git_update.apply_or_continue(case.installation, target=target, update_intent="software")
        pending = read_update(case.installation)
        _review(directory, pending, effects=pending["review_effects"])
        git_update.apply_or_continue(case.installation, expected_request_id=pending["request_id"])
        return pending

    held = dispatch()
    monkeypatch.setattr(git_update, "_WEBSITE_PREDECESSOR" if website else "_FIRST_UPGRADE_PREDECESSOR", held["before"])

    def withdraw(*args):
        _decline(directory, held)
        return []

    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "_at_work", withdraw)
        if interrupted:
            # The same unit and target can have an older, normally closed refusal.
            earlier = held["request_id"]
            git_update._run_native_update(case.installation)
            held = dispatch()
            assert held["request_id"] != earlier

            def lost(store, request_id):
                assert request_id == held["request_id"] and not Path(held["candidate_source"]).exists()
                raise KeyboardInterrupt
            patch.setattr(git_update, "_put_back_replaced", lost)
            with pytest.raises(KeyboardInterrupt):
                git_update._run_native_update(case.installation)
        else:
            restored = git_update._run_native_update(case.installation)
    if interrupted:
        case.job_state = "failed"
        restored = git_update.apply_or_continue(case.installation, expected_request_id=held["request_id"])["update"]
        with UpdateStore(case.installation) as store:
            with pytest.raises(UpdateError, match="inspect the original"):
                git_update._require_previous_worker(store, restored)
            script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))
            verify = script["verify_closed_worker"]
            with pytest.raises(ValueError, match="refusal"):
                verify(store, restored, previous["request_id"], target, case.native)
            with pytest.raises(ValueError, match="refusal"):
                verify(store, restored, earlier, target, case.native)
            if notice_cut:
                frame = git_update._read_progress(case.installation, restored["request_id"])
                text = git_update._progress_text(frame)
                assert frame["next"] == "inspect" and "host update continue" not in text
                assert f"--apply --resume {held['request_id']}" in text
                assert restored["notice_reconciled"] == rec["notice_reconciled"]
                assert restored.get("job_outcome") == rec.get("job_outcome")
            binding = restored["first_worker_refusal"]
            wrong_attempt = dict(binding, attempt=binding["attempt"] + 1)
            with pytest.raises(ValueError, match="refusal"):
                verify(store, dict(restored, first_worker_refusal=wrong_attempt), held["request_id"], target, case.native)
            assert store.load() == restored
            case.job_state = "running"
            with pytest.raises(ValueError):
                verify(store, restored, held["request_id"], target, case.native)
            case.job_state = "failed"
            from claudlobby import update_job
            with monkeypatch.context() as patch:
                patch.setattr(update_job, "observe_restart_notice", lambda *_: not notice_on)
                with pytest.raises(ValueError, match="Cannot verify"):
                    verify(store, restored, held["request_id"], target, case.native)
            assert store.load() == restored
            runs = list(case.dispatches)
            verify(store, restored, held["request_id"], target, case.native)
            assert case.dispatches == runs
            if notice_cut:
                checked = store.load()
                assert checked["notice_reconciled"] == rec["notice_reconciled"]
                assert checked.get("job_outcome") == rec.get("job_outcome")
                assert "verified_at" in checked["first_worker_refusal"]
            git_update._require_previous_worker(store, store.load())
    assert restored["request_id"] == previous["request_id"] and git_update.healthy_done(restored)
    refused = git_update._read_closed(case.root / "state", held["request_id"])
    assert refused["refused"] and "declined" in refused["reason"]
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    assert read_update(case.installation)["request_id"] != held["request_id"]


def test_software_preparation_refusal_then_notice_only_recovery(tmp_path, monkeypatch):
    from claudlobby import update_entry, update_job
    from claudlobby.active_config import read_current_config
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    target = case.add_target()
    before = read_current_config(case.root, installation=case.installation)
    manifest = Path(before["fleets"]["web-app"]["manifest"])
    pending = manifest.read_bytes() + b"\n# pending before preparation\n"
    manifest.write_bytes(pending)
    runs = list(case.dispatches)
    old = read_update(case.installation)

    def refuse(*args):
        raise UpdateError("candidate cannot retain these settings")

    with monkeypatch.context() as patch:
        patch.setattr(update_entry, "_render_candidate", refuse)
        with pytest.raises(UpdateError, match="cannot retain") as error:
            git_update.apply_or_continue(case.installation, target=target, update_intent="software")
        assert "host update apply" not in str(error.value) and "software update" in str(error.value)
    kept = read_update(case.installation)
    assert kept["request_id"] == old["request_id"]
    assert kept["retired_basis"]["publication"] == before["fingerprint"]
    assert not kept["maintenance"] and case.dispatches == runs
    assert manifest.read_bytes() == pending

    git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    request = read_update(case.installation)["request_id"]
    assert case.dispatches == runs + [request]

    class Cut(BaseException):
        pass

    def cut(*args, **kwargs):
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(update_job, "set_restart_notice", cut)
        with pytest.raises(Cut):
            case.run_job()
    interrupted = read_update(case.installation)
    assert interrupted["phase"] == "done" and not git_update.healthy_done(interrupted)
    for other in ({"update_intent": "settings"}, {"target": target}):
        with pytest.raises(UpdateError, match="original request"):
            git_update.apply_or_continue(case.installation, **other)
    assert read_update(case.installation) == interrupted
    case.job_state = "running"
    assert git_update.apply_or_continue(case.installation, expected_request_id=request)["job"]["dispatch"] == "attached"
    with UpdateStore(case.installation):
        assert git_update.apply_or_continue(case.installation, expected_request_id=request)["job"]["dispatch"] == "attached"
        with pytest.raises(UpdateError, match="original request"):
            git_update.apply_or_continue(case.installation, update_intent="settings")
    case.job_state = "failed"
    assert read_update(case.installation) == interrupted
    done = git_update.apply_or_continue(case.installation, expected_request_id=request)["update"]
    assert git_update.healthy_done(done) and done["request_id"] == request
    assert manifest.read_bytes() == pending and case.dispatches == runs + [request]
    current = read_current_config(case.root, installation=case.installation)
    assert current["revision"] == target and current["fleets"] == before["fleets"]
    assert git_update.apply_or_continue(case.installation, target=target, update_intent="software")[
        "dispatch"] == "nothing_to_do"
    assert read_update(case.installation) == done and case.dispatches == runs + [request]


def _settings_command(case, monkeypatch, capsys, *argv):
    from claudlobby import installation
    args = ["--root", str(case.root), *argv, "--json"]
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(git_update, "__file__", str(case.installation.bin / "claudlobby-update"))
        assert installation._update_route(args)
        code = git_update._entry(args)
    line = capsys.readouterr().out
    assert len(line.splitlines()) == 1
    return code, json.loads(line)


def test_config_apply_reviews_the_frozen_edits_and_declines_only_that_request(tmp_path, monkeypatch, capsys):
    import yaml
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    # A host override can share the basename of the separate account policy.
    case.settings = case.settings.rename(case.settings.with_name("settings.json"))
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(case.settings))
    _boots_again(case)
    _recorded_source(case, tmp_path)
    runs = list(case.dispatches)
    original = read_update(case.installation)
    manifest = case.root / "local/web-app/fleet.yaml"
    proposal = yaml.safe_load(manifest.read_bytes())
    bots = proposal["fleet"]["bots"]
    bots["engineer"]["model"] = "haiku"
    bots["lead"]["guardrails"] = ["verify-rollout"]
    bots["lead"]["env"] = {"EXAMPLE_PRIVATE": "private-value"}
    bots["engineer"]["permission_mode"] = "plan"
    case.settings.write_text(case.settings.read_text() + "    update-restart-notice:\n      enroll: false\n")
    edits = yaml.safe_dump(proposal).encode()
    manifest.write_bytes(edits)

    def run(*args):
        return _settings_command(case, monkeypatch, capsys, *args)

    code, review = run("config", "apply")
    assert code == 6 and review["outcome"] == "review_needed"
    assert review["revision"] == original["target"] and review["result_version"] == 1
    assert "private-value" not in json.dumps(review)
    assert "EXAMPLE_PRIVATE" not in json.dumps(review)
    assert dict(fleet="web-app", bot="engineer", setting="permission_mode",
                before="auto", after="plan") in review["changes"]
    assert review["restart_notice"] == dict(before=True, after=False, after_restore="remove")
    git_update._show_settings(read_update(case.installation), review)
    text = capsys.readouterr().out
    assert "permission_mode  auto -> plan" in text
    assert "update-restart-notice  enrolled -> off" in text and "remove after restore" in text
    assert any(c["setting"] == "model" and c["after"] == "haiku" for c in review["changes"])
    assert any(c["setting"] == "guardrails" for c in review["changes"])
    assert dict(fleet="web-app", bot="lead", setting="private") in review["changes"]
    assert review["services"] and review["render"] and review["review"]
    held = read_update(case.installation)
    assert not held["maintenance"] and case.dispatches == runs
    assert run("config", "apply") == (code, review)
    cmd = ("host", "update", "continue", "--expected-request")
    assert run(*cmd, original["request_id"], "--approve", review["review"])[0] == 7
    assert run(*cmd, review["request_id"], "--decline", "0" * 64)[0] == 7
    assert read_update(case.installation) == held
    code, result = run(*cmd, review["request_id"], "--decline", review["review"])
    assert code == 6 and result["outcome"] == "declined"
    assert read_update(case.installation)["declined_render"] == review["render"]
    assert manifest.read_bytes() == edits and case.dispatches == runs

    # The same restart list cannot authorize a new permission.
    bots["engineer"]["tool_permissions"]["allow"].append("Read(./notes/**)")
    manifest.write_text(yaml.safe_dump(proposal))
    code, changed = run("config", "apply")
    assert code == 6 and changed["services"] == review["services"]
    assert changed["review"] != review["review"] and changed["render"] != review["render"]
    assert any(c["setting"] == "allow" and c["after"] == c["before"] + 1 for c in changed["changes"])
    assert "notes/" not in json.dumps(changed)
    assert run(*cmd, changed["request_id"], "--approve", review["review"])[0] == 7
    assert case.dispatches == runs


@pytest.mark.parametrize("cut", ["close_untouched_update", "_put_back_replaced"])
def test_config_apply_only_dispatches_the_reviewed_render(tmp_path, monkeypatch, capsys, cut):
    import yaml
    from claudlobby.active_config import read_current_config
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    previous = read_current_config(case.root, installation=case.installation)
    manifest = case.root / "local/web-app/fleet.yaml"
    proposal = yaml.safe_load(manifest.read_bytes())
    proposal["fleet"]["bots"]["engineer"]["model"] = "haiku"
    proposal["fleet"]["bots"]["lead"]["extra_flags"] = ["--verbose"]
    manifest.write_text(yaml.safe_dump(proposal))
    runs = list(case.dispatches)
    case.trace.clear()
    monkeypatch.setattr(git_update, "_fetch_prepared_target", lambda *_: pytest.fail("settings fetched software"))
    pid = _timer_during_review(monkeypatch)

    def run(*args):
        return _settings_command(case, monkeypatch, capsys, *args)

    code, review = run("config", "apply")
    assert code == 6 and review["outcome"] == "review_needed"
    request = review["request_id"]
    assert case.dispatches == runs
    pid[0] = 22
    # Lose the terminal after dispatch. Observe the same request through its real publication.
    def disconnect(_installation, args, **kwargs):
        assert args.expected_request == request
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_follow_progress", disconnect)
        code, answer = run("host", "update", "continue", "--expected-request", request, "--approve", review["review"])
    assert code == 130 and answer["request_id"] == request and answer["next"] == "inspect"
    assert case.dispatches == runs + [request] and "connectors" not in case.trace
    assert git_update.healthy_done(case.run_job())
    current = read_current_config(case.root, installation=case.installation)
    assert current["revision"] == previous["revision"]
    assert current["fleets"]["web-app"]["fleet"] == manifest.read_text()
    record = read_update(case.installation)
    assert record["request_id"] == request
    # Interrupt a new no-op while closing it. The retained predecessor is not this reply.
    with monkeypatch.context() as patch:
        def interrupt(*_args):
            raise KeyboardInterrupt
        patch.setattr(git_update, cut, interrupt)
        code, interrupted = run("config", "apply")
    closing = read_update(case.installation)["request_id"]
    assert code == 130 and interrupted["request_id"] == closing and closing != request
    assert interrupted["revision"] == previous["revision"] and interrupted["next"] == "inspect"
    receipt = git_update._read_closed(case.root / "state", closing)
    code, frame = run("host", "update", "status", "--progress", "--expected-request", closing)
    assert code == 6 and frame["request_id"] == closing
    assert (frame["state"], frame["next"]) == ("interrupted", "continue")
    assert frame["stopped"] == git_update._closing_view(receipt)["message"]
    assert "--expected-request " + closing in frame["stopped"]
    code, closed = run("host", "update", "continue", "--expected-request", closing)
    assert code == 6 and closed["request_id"] == closing and closed["next"] == "review"
    assert read_update(case.installation)["request_id"] == request

    # Legacy no-op after a settings publication must retain the host update envelope.
    monkeypatch.setattr(git_update, "apply_or_continue", lambda *a, **kw: dict(
        update=record, dispatch="nothing_to_do", message="Already current."))
    code, result = run("host", "update", "apply")
    assert code == 0 and result["dispatch"] == "nothing_to_do" and result["message"] == "Already current."
    assert result["update"]["request_id"] == request and "candidate_config" not in result["update"]


def test_config_apply_leaves_current_settings_and_sessions_alone(tmp_path, monkeypatch, capsys):
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    runs, before = list(case.dispatches), read_update(case.installation)
    case.trace.clear()
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 0 and answer["outcome"] == "unchanged"
    assert case.dispatches == runs and "connectors" not in case.trace
    assert read_update(case.installation)["request_id"] == before["request_id"]

    # A terminal can disappear after saving the empty review but before closing it.
    with pytest.raises(UpdateError, match="settings review"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    held = read_update(case.installation)
    code, answer = _settings_command(case, monkeypatch, capsys, "host", "update", "continue",
                                     "--expected-request", held["request_id"], "--approve", held["review_effects"])
    assert code == 6 and answer["outcome"] == "stale" and answer["next"] == "review"
    assert read_update(case.installation)["request_id"] == before["request_id"] and case.dispatches == runs

    with pytest.raises(UpdateError, match="settings review"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    manifest = case.root / "local/web-app/fleet.yaml"
    manifest.write_bytes(manifest.read_bytes() + b"\n# later\n")
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "review_needed"
    assert case.dispatches == runs


def test_config_apply_holds_swapped_native_accounts(tmp_path, monkeypatch, capsys):
    import yaml
    from tests.test_update_addition import _computer, _start, _team

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    (path, raw), = _team(case).items()
    document = yaml.safe_load(raw)
    fleet = document["fleet"]
    other = tmp_path / "home/other"
    other.mkdir()
    fleet["accounts"]["other"] = str(other)
    fleet["bots"]["engineer"]["account"] = "other"
    _start(case, files={path: yaml.safe_dump(document).encode()})
    assert git_update.healthy_done(case.run_job())
    _recorded_source(case, tmp_path)
    before = list(case.dispatches)
    accounts = fleet["accounts"]
    accounts["default"], accounts["other"] = accounts["other"], accounts["default"]
    Path(path).write_text(yaml.safe_dump(document))
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "account_review_required"
    assert answer["next"] == "decline" and case.dispatches == before
    assert not read_update(case.installation)["maintenance"]


def test_config_apply_cannot_review_a_changed_rule_without_the_published_text(tmp_path, monkeypatch, capsys):
    import yaml
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    runs = list(case.dispatches)
    team = case.root / "local/web-app"
    manifest = team / "fleet.yaml"
    proposal = yaml.safe_load(manifest.read_bytes())
    proposal["fleet"]["bots"]["lead"]["guardrails"] = ["verify-rollout"]
    manifest.write_text(yaml.safe_dump(proposal))
    (team / "runtime/bots/lead/CLAUDE.md").rename(tmp_path / "missing-policy")
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "output_review_required"
    assert answer["next"] == "decline" and "CLAUDE.md" not in json.dumps(answer)
    cmd = ("host", "update", "continue", "--expected-request", answer["request_id"])
    assert _settings_command(case, monkeypatch, capsys, *cmd, "--approve", answer["review"])[0] == 6
    assert "settings_confirmation" not in read_update(case.installation)
    assert _settings_command(case, monkeypatch, capsys, *cmd, "--decline", answer["review"])[1]["outcome"] == "declined"
    assert case.dispatches == runs


def test_config_apply_holds_unreviewable_account_changes(tmp_path, monkeypatch, capsys):
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    runs = list(case.dispatches)
    policy = tmp_path / "home/account/settings.json"
    policy.write_text('{"permissions":{"deny":["Read(./private-data/**)"]}}')
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "account_review_required"
    assert answer["next"] == "decline" and "private-data" not in json.dumps(answer)
    cmd = ("host", "update", "continue", "--expected-request", answer["request_id"])
    assert _settings_command(case, monkeypatch, capsys, *cmd, "--approve", answer["review"])[0] == 6
    assert "settings_confirmation" not in read_update(case.installation)
    assert _settings_command(case, monkeypatch, capsys, *cmd, "--decline", answer["review"])[1]["outcome"] == "declined"
    assert case.dispatches == runs and "private-data" in policy.read_text()


def test_config_apply_can_be_reviewed_after_the_first_start_of_a_bot(tmp_path, monkeypatch, capsys):
    """The start's own answers in the account aren't a change of the account, so the edits aren't held for one."""
    import yaml
    from claudlobby.active_config import read_current_config
    from tests.test_update_addition import _boots_again, _computer
    from tests.test_update_later_version import _a_bot_starts

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    _a_bot_starts(tmp_path / "home/account")
    manifest = case.root / "local/web-app/fleet.yaml"
    proposal = yaml.safe_load(manifest.read_bytes())
    proposal["fleet"]["bots"]["engineer"]["model"] = "haiku"
    manifest.write_text(yaml.safe_dump(proposal))
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "review_needed"
    assert "inputs" not in answer["categories"]
    runs = list(case.dispatches)
    # The update's job runs only below, so the command itself has no end to report yet.
    _settings_command(case, monkeypatch, capsys, "host", "update", "continue", "--expected-request",
                      answer["request_id"], "--approve", answer["review"])
    assert case.dispatches == runs + [answer["request_id"]]
    assert git_update.healthy_done(case.run_job())
    assert read_current_config(case.root, installation=case.installation)["fleets"]["web-app"]["fleet"] == manifest.read_text()


def test_config_apply_requires_local_review_and_keeps_eof_undecided(tmp_path, monkeypatch, capsys):
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    manifest.write_bytes(manifest.read_bytes() + b"\n# private note\n")
    before = list(case.dispatches)
    command = ["--root", str(case.root), "config", "apply"]
    monkeypatch.setattr(git_update, "__file__", str(case.installation.bin / "claudlobby-update"))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    def eof(_prompt):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    assert git_update._entry(command) == 6
    held = read_update(case.installation)
    assert "private note" not in capsys.readouterr().out
    assert held["awaiting_review"] and not held.get("settings_confirmation")
    assert git_update.stopped_view(held)["next"] == "claudlobby config apply"
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert git_update._entry(command) == 6
    assert case.dispatches == before
    assert git_update.stopped_view(read_update(case.installation))["next"].endswith(held["request_id"])
    _review(directory, held, effects=held["review_effects"])
    code, answer = _settings_command(case, monkeypatch, capsys, "host", "update", "continue",
                                     "--expected-request", held["request_id"])
    assert code == 0 and answer["request_id"] == held["request_id"] and "private note" not in json.dumps(answer)
    assert case.dispatches == before + [held["request_id"]]


@pytest.mark.parametrize("selector", ["missions", "alias/../charter.md"])
def test_config_apply_refuses_an_invalid_charter_before_dispatch(tmp_path, monkeypatch, selector):
    import yaml
    from claudlobby.config_plan import PlanError

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    directory.rmdir()
    _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    missions = manifest.parent / "missions"
    (missions / "nested").mkdir(parents=True)
    if ".." in selector:
        (manifest.parent / "alias").symlink_to(missions / "nested")
        (manifest.parent / "charter.md").write_text("Lexical target")
        (missions / "charter.md").write_text("Launch target")
    proposal = yaml.safe_load(manifest.read_bytes())
    proposal["fleet"].update(mission="Reviewed mission.", mission_file=selector)
    proposal["fleet"]["bots"]["engineer"]["model"] = "haiku"
    manifest.write_text(yaml.safe_dump(proposal))
    before = list(case.dispatches)
    with pytest.raises(PlanError, match="mission_file"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    assert case.dispatches == before and not read_update(case.installation)["maintenance"]


@pytest.mark.parametrize("cut", ["decline", "retired", "confirmed", "quiesce", "reserved"])
def test_config_apply_recovers_a_saved_choice_before_dispatch(tmp_path, monkeypatch, capsys, cut):
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    directory.rmdir()
    _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    edits = manifest.read_bytes() + b"\n# proposal\n"
    manifest.write_bytes(edits)
    runs = list(case.dispatches)
    code, review = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and review["outcome"] == "review_needed"
    request = review["request_id"]
    command = ("host", "update", "continue", "--expected-request", request)
    approve = cut in {"confirmed", "quiesce", "reserved"}
    stage = {"decline": "_finish_refusal", "retired": "_retire_candidate_render",
             "confirmed": "apply_or_continue", "quiesce": "_check_dispatch_decision",
             "reserved": "_run_dispatched"}[cut]
    original = getattr(git_update, stage)

    def interrupt(*args, **kwargs):
        if cut == "retired":
            original(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(git_update, stage, interrupt)
        code, answer = _settings_command(case, monkeypatch, capsys, *command,
                                         "--approve" if approve else "--decline", review["review"])
    assert code == 130 and answer["request_id"] == request and case.dispatches == runs
    held = read_update(case.installation)
    assert not held["maintenance"]
    if cut == "reserved":
        assert held["job_dispatch"]["state"] == "pending"
        # Exercise the real reader through a changing observation, then a stable one.
        states = iter(["inactive", "running", "inactive", "inactive"])

        def support(store, *, deadline=None):
            jobs, installation, adapter = case._jobs(store)
            if deadline is not None:
                jobs.observe_update_job = lambda *a, **kw: {
                    "target": held["updater_job"]["target"], "state": next(states)}
            return jobs, installation, adapter

        monkeypatch.setattr(git_update, "_retained_job", support)
        monkeypatch.setattr(git_update, "_authorize_retained_operator", lambda *a, **kw: None)
        _, changing = _settings_command(case, monkeypatch, capsys, "host", "update", "status",
                                       "--progress", "--expected-request", request)
        assert changing["state"] == "unknown" and changing["next"] == "inspect"
    else:
        assert not held.get("job_dispatch")
        assert held["phase"] == ("quiesce" if cut == "quiesce" else "prepare")
        # A foreground caller can still be preparing this exact request.
        with git_update.UpdateStore(case.installation):
            _, active = _settings_command(case, monkeypatch, capsys, "host", "update", "status",
                                          "--progress", "--expected-request", request)
            assert active["next"] == "inspect" and not active["stopped"]
            assert "stopped" not in git_update._status(case.installation, "status")
    code, frame = _settings_command(case, monkeypatch, capsys, "host", "update", "status",
                                    "--progress", "--expected-request", request)
    assert code == 6 and frame["request_id"] == request and frame["next"] == "continue"
    if cut == "reserved":
        assert frame["worker"] == "inactive" and next(states, None) is None
    else:
        assert git_update.stopped_view(held)["next"] == "claudlobby " + " ".join(command)
    code, result = _settings_command(case, monkeypatch, capsys, *command)
    assert code == (0 if approve else 6) and result["request_id"] == request
    assert case.dispatches == runs + ([request] if approve else [])
    if not approve:
        assert result["outcome"] == "declined" and result["next"] == "review"
        assert read_update(case.installation)["phase"] == "done"
    assert manifest.read_bytes() == edits


@pytest.mark.parametrize("interrupted", [False, True])
def test_config_apply_does_not_publish_an_edit_after_the_preview(tmp_path, monkeypatch, capsys, interrupted):
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    directory.rmdir()
    _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    manifest.write_bytes(manifest.read_bytes() + b"\n# proposal\n")
    before = list(case.dispatches)
    code, held = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and held["outcome"] == "review_needed"
    later = manifest.read_bytes() + b"\n# later\n"
    if interrupted:
        # A late edit after saving pending dispatch is caught by the final check.
        # Its closure receipt exists while the original request is still current.
        submit = git_update._run_dispatched

        def edit_before_submission(*args):
            manifest.write_bytes(later)
            return submit(*args)

        monkeypatch.setattr(git_update, "_run_dispatched", edit_before_submission)
    else:
        manifest.write_bytes(later)

    # Match the installed application process boundary on a refused prepare stage.
    from claudlobby.config_plan import ConfigInputChanged

    def stage(*args, **kwargs):
        try:
            return case.stage(*args, **kwargs)
        except ConfigInputChanged as exc:
            raise UpdateError(str(exc)) from exc

    monkeypatch.setattr(git_update, "_application_stage", stage)
    code, answer = _settings_command(case, monkeypatch, capsys, "host", "update", "continue",
                                     "--expected-request", held["request_id"], "--approve", held["review"])
    if interrupted:
        assert (code, answer["outcome"], answer["next"]) == (6, "incomplete", "continue")
        assert read_update(case.installation)["request_id"] == answer["request_id"] == held["request_id"]
        # Lose the late refusal reply after the attempt was reserved. A live
        # worker still takes precedence over a receipt for the same request.
        for worker, action in (("running", "wait"), ("inactive", "continue")):
            with monkeypatch.context() as patch:
                patch.setattr(git_update, "_observe_progress", lambda store, rec: dict(
                    key=git_update._observation_key(rec), state=worker, deadline=git_update.time.monotonic() + 1))
                code, frame = _settings_command(case, monkeypatch, capsys, "host", "update", "status",
                                               "--progress", "--expected-request", held["request_id"])
            assert frame["next"] == action and frame["request_id"] == held["request_id"]
        assert code == 6 and frame["state"] == "interrupted" and held["request_id"] in frame["stopped"]
        code, answer = _settings_command(case, monkeypatch, capsys, "host", "update", "continue",
                                        "--expected-request", held["request_id"])
    assert read_update(case.installation)["phase"] == "done"
    assert code == 6 and answer["outcome"] == "stale" and answer["next"] == "review"
    assert case.dispatches == before and not read_update(case.installation)["maintenance"]
    assert manifest.read_bytes() == later

    # A lost reply must be recoverable even if a healthy predecessor is current again.
    request = held["request_id"]
    code, frame = _settings_command(case, monkeypatch, capsys, "host", "update", "status",
                                    "--progress", "--expected-request", request)
    assert frame["request_id"] == request
    if interrupted:
        assert read_update(case.installation)["request_id"] != request
        assert code == 7 and frame["state"] == "request_changed" and "was closed" in frame["stopped"]
    else:
        assert code == 6 and frame["state"] == "refused" and frame["next"] == "review"
    argv = ["--root", str(case.root), "host", "update", "continue",
            "--expected-request", request, "--approve", held["review"]]
    assert git_update._settings_cli(case.installation, argv, deciding=True) == 7
    assert f"host update status --progress --expected-request {request}" in capsys.readouterr().out
    assert case.dispatches == before


@pytest.mark.parametrize("live_charter", [None, "library/charter.md", "fleet.yaml"])
def test_settings_hold_requires_exact_choice_and_cannot_advance_code(tmp_path, monkeypatch, live_charter):
    import yaml
    from claudlobby.active_config import read_current_config
    from claudlobby.config_plan import ConfigInputChanged
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    original = read_current_config(case.root, installation=case.installation)
    manifest = Path(original["fleets"]["web-app"]["manifest"])
    local_rule = manifest.parent / "library/guardrails/local.md"
    local_rule.parent.mkdir(parents=True, exist_ok=True)
    local_rule.write_text("# Local rule\nApproved wording.\n")
    proposal = yaml.safe_load(manifest.read_bytes())
    voice = manifest.parent / "custom.md"
    voice.write_text("## Voice: Example\nReviewed voice.\n")
    proposal["fleet"]["bots"]["engineer"]["voice"] = voice.name
    if not live_charter:
        # A linked skill's nested links are recorded outside the overlay.
        skill = tmp_path / "notes"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: notes\n---\n# Notes\n")
        helper = skill / "helper.md"
        helper.write_text("Reviewed helper.")
        (skill / "alias.md").symlink_to(helper.name)
        link = manifest.parent / "library/skills/notes"
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(skill)
        proposal["fleet"]["bots"]["engineer"]["skills"] = ["notes"]
    if live_charter:
        charter = manifest.parent / live_charter
        if charter != manifest:
            charter.write_text("# Charter\nReviewed mission.\n")
        proposal["fleet"].update(mission="Reviewed mission.", mission_file=live_charter)
    pending = yaml.safe_dump(proposal).encode()
    manifest.write_bytes(pending)
    runs = list(case.dispatches)
    with pytest.raises(UpdateError, match="separate local operation"):
        git_update.apply_or_continue(case.installation, target=case.add_target(), update_intent="settings")
    with pytest.raises(UpdateError, match="settings review"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    held = read_update(case.installation)
    assert held["before"] == held["target"] == original["revision"]
    assert not held["maintenance"] and case.dispatches == runs
    request = held["request_id"]
    with pytest.raises(UpdateError, match="planned effects"):
        git_update.review_settings(case.installation, request, "0" * 64, approve=True)
    assert read_update(case.installation) == held
    git_update.review_settings(case.installation, request, held["review_effects"], approve=True)
    git_update.apply_or_continue(case.installation, expected_request_id=request)
    assert case.dispatches == runs + [request]

    # A later edit after services have stopped belongs to the next review.
    from claudlobby import update_operation
    publish = update_operation.apply_publication
    later = pending + b"\n# next proposal\n"

    next_host = case.settings.read_bytes() + b"    update-restart-notice:\n      enroll: false\n"

    if live_charter == "fleet.yaml":
        # A live charter still needs the final check even when its declaration was copied.
        record_changes = update_operation._record_changed_teams

        def edit_after_launch(store, record, current):
            record_changes(store, record, current)
            manifest.write_bytes(later)

        monkeypatch.setattr(update_operation, "_record_changed_teams", edit_after_launch)
        with pytest.raises(ConfigInputChanged, match="fleet.yaml"):
            case.run_job()
        retained = read_update(case.installation)
        assert retained["phase"] == "restore" and retained["config_committed"]
        assert retained["request_id"] == request and manifest.read_bytes() == later
        return

    def edit_after_stops(plan, store):
        assert store.load()["maintenance"]
        manifest.write_bytes(later)
        case.settings.write_bytes(next_host)
        local_rule.write_text("# Local rule\nLater wording.\n")
        if not live_charter:
            helper.write_text("Later helper.")
            voice.write_text("## Voice: Example\nLater voice.\n")
        if live_charter:
            assert set(plan.effects["restore_charters"].values()) == {str(charter)}
            charter.write_text("# Charter\nLater mission.\n")
        return publish(plan, store)

    monkeypatch.setattr(update_operation, "apply_publication", edit_after_stops)
    if live_charter:
        # Workers read this authored path, even when it is inside a copied overlay.
        with pytest.raises(ConfigInputChanged, match="charter.md"):
            case.run_job()
        retained = read_update(case.installation)
        assert retained["maintenance"] and retained["request_id"] == request
        assert read_current_config(case.root, installation=case.installation) == original
        assert "Later mission" in charter.read_text()
        return
    assert git_update.healthy_done(case.run_job())
    current = read_current_config(case.root, installation=case.installation)
    assert current["revision"] == original["revision"]
    assert current["fleets"]["web-app"]["fleet"] == pending.decode()
    assert manifest.read_bytes() == later and case.settings.read_bytes() == next_host
    assert "Later wording" in local_rule.read_text()
    assert "Later voice" in voice.read_text()
    assert helper.read_text() == "Later helper."
    assert (manifest.parent / "runtime/bots/engineer/.claude/skills/notes/alias.md").read_text() == "Reviewed helper."
    instructions = (manifest.parent / "runtime/bots/engineer/CLAUDE.md").read_text()
    assert "Reviewed voice" in instructions and "Later voice" not in instructions
    assert read_update(case.installation)["restart_notice"]["on"] is True


def test_late_canary_enrollment_sticks_to_confirmed_settings(tmp_path, monkeypatch):
    case, directory = _enrolled_team(tmp_path, monkeypatch)
    directory.rmdir()
    _recorded_source(case, tmp_path)
    manifest = case.root / "local/web-app/fleet.yaml"
    manifest.write_bytes(manifest.read_bytes() + b"\n# pending change before enrollment\n")
    runs = list(case.dispatches)
    with pytest.raises(UpdateError, match="settings review"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    held = read_update(case.installation)
    request = held["request_id"]
    git_update.review_settings(case.installation, request, held["review_effects"], approve=True)
    directory.mkdir(mode=0o700)
    for _ in range(2):
        with pytest.raises(UpdateError, match="approval"):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
        assert "promotion" in read_update(case.installation) and case.dispatches == runs
        if directory.exists():
            directory.rmdir()
    directory.mkdir(mode=0o700)
    _review(directory, held, effects=held["review_effects"])
    git_update.apply_or_continue(case.installation, expected_request_id=request)
    assert case.dispatches == runs + [request]


@pytest.mark.parametrize("when", ["decision", "input", "enrollment", "decline"])
def test_a_withdrawn_choice_cannot_return_before_dispatch(tmp_path, monkeypatch, when):
    from claudlobby import update_job, update_operation

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    target, runs = case.add_target(), list(case.dispatches)
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    held = read_update(case.installation)
    request = held["request_id"]
    _, decline = _decline(directory, held)
    approved = _review(directory, held, effects=held["review_effects"])
    check = update_operation.verify_prepared_update
    manifest = case.root / "local/web-app/fleet.yaml"
    old = manifest.read_bytes()
    reads = []

    def read(_installation):
        reads.append(True)
        return decline if len(reads) == 3 else approved

    def change(store, adapter):
        assert store.load()["finalized"]
        if when == "input":
            manifest.write_bytes(old + b"\n# later edit\n")
        elif when == "decline":
            _decline(directory, held)
        else:
            monkeypatch_notice.setattr(update_job, "observe_restart_notice",
                                       lambda *args: not held["publication_basis"]["restart_notice"])
        return check(store, adapter)

    with monkeypatch.context() as monkeypatch_notice:
        if when == "decision":
            monkeypatch_notice.setattr(git_update, "_review_decision", read)
        else:
            monkeypatch_notice.setattr(update_operation, "verify_prepared_update", change)
        with pytest.raises(ValueError, match="declined|changed|differs"):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
    manifest.write_bytes(old)
    _review(directory, held, effects=held["review_effects"])
    if when == "decision":
        assert read_update(case.installation)["declined_render"] == held["candidate_render"]
        assert git_update.apply_or_continue(case.installation, expected_request_id=request)["dispatch"] == "nothing_pending"
    else:
        with pytest.raises(UpdateError, match="closed"):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
    assert case.dispatches == runs
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    assert read_update(case.installation)["request_id"] != request and case.dispatches == runs


@pytest.mark.parametrize("cut", ["pending", "worker", "scope", "waiting", "receipt", "source", "delayed", "idle", "lock"])
def test_withdrawal_across_dispatch_never_starts_the_update(tmp_path, monkeypatch, cut):
    from claudlobby import update_operation

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    target, runs = case.add_target(), list(case.dispatches)
    with pytest.raises(UpdateError, match="canary approval"):
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    held = read_update(case.installation)
    request = held["request_id"]
    _review(directory, held, effects=held["review_effects"])

    def resume():
        return git_update.apply_or_continue(case.installation, expected_request_id=request)

    saved = []

    def cut_before_start(*args):
        saved.extend(args)
        raise InterruptedError("before native start")

    if cut in {"pending", "receipt", "delayed"}:
        with monkeypatch.context() as patch:
            patch.setattr(git_update, "_run_dispatched", cut_before_start)
            with pytest.raises(InterruptedError, match="before native start"):
                resume()
        assert read_update(case.installation)["job_dispatch"]["state"] == "pending"
        if cut == "delayed":
            resume()
            runs.append(request)
            with pytest.raises(UpdateError, match="dispatch"):
                git_update._run_dispatched(*saved)
        if cut == "receipt":
            receipt = case.installation.directory / "preparation.json"
            before = receipt.read_bytes()
            receipt.unlink()
            with pytest.raises(UpdateError, match="receipt"):
                git_update._run_dispatched(*saved)
            with pytest.raises(UpdateError, match="receipt"):
                resume()
            assert case.dispatches == runs
            receipt.write_bytes(before)
        _decline(directory, held)
        with pytest.raises(UpdateError, match="declined"):
            resume()
        with pytest.raises(UpdateError, match="closed|dispatch"):
            git_update._run_dispatched(*saved)
    elif cut in {"waiting", "source", "lock"}:
        resume()
        runs.append(request)
        path = (case.installation.directory / "preparation.json" if cut != "waiting"
                else Path(read_update(case.installation)["candidate_config"]["fleets"]["web-app"]["manifest"]))
        before = path.read_bytes()

        def edit_during_wait(*_):
            if cut == "lock":
                path.write_text(json.dumps(dict(json.loads(before), lock_sha256="0" * 64)))
            elif cut == "source":
                path.write_text(json.dumps(dict(json.loads(before), ref="some-other-ref")))
            else:
                path.write_bytes(before + b"\n# edited during the idle wait\n")
            return True

        with monkeypatch.context() as patch:
            patch.setattr(update_operation, "_wait_for_all", edit_during_wait)
            with pytest.raises(ValueError, match="changed|differs"):
                case.run_job()
        path.write_bytes(before)
    elif cut in {"worker", "idle"}:
        resume()

        def first_look(*args, **kwargs):
            _decline(directory, held)
            return []  # no sleep, but the first native idle scan took time

        with monkeypatch.context() as patch:
            if cut == "idle":
                patch.setattr(update_operation, "_at_work", first_look)
            else:
                _decline(directory, held)
            with pytest.raises(UpdateError, match="declined"):
                case.run_job()
        runs.append(request)
    else:
        freeze = update_operation.freeze_service_intent

        def changed(*args, **kwargs):
            rows = freeze(*args, **kwargs)
            if read_update(case.installation).get("finalized"):
                rows[0]["phase"] = "other"
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(update_operation, "freeze_service_intent", changed)
            with pytest.raises(ValueError, match="native service intent"):
                resume()
    _review(directory, held, effects=held["review_effects"])
    if cut != "scope":
        assert resume()["dispatch"] == "closed"
    with pytest.raises(UpdateError, match="closed"):
        resume()
    assert case.dispatches == runs and read_update(case.installation)["target"] != target


@pytest.mark.parametrize("explicit", [False, True])
def test_declined_settings_carry_only_the_previous_publication_into_software(tmp_path, monkeypatch, explicit):
    from claudlobby.active_config import read_current_config
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    later, _ = _recorded_source(case, tmp_path)
    active = read_current_config(case.root, installation=case.installation)
    pending = Path(active["fleets"]["web-app"]["manifest"])
    edit = pending.read_bytes() + b"\n# declined but still pending\n"
    pending.write_bytes(edit)
    target = case.add_target()
    runs = list(case.dispatches)
    with pytest.raises(UpdateError, match="settings review"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    hold = read_update(case.installation)
    with pytest.raises(UpdateError, match="declined"):
        git_update.review_settings(case.installation, hold["request_id"], hold["review_effects"], approve=False)
    declined = read_update(case.installation)
    assert declined["declined_render"] == hold["awaiting_review"]
    assert case.dispatches == runs and not declined["config_committed"]
    if explicit:
        with pytest.raises(UpdateError, match="config apply"):
            git_update.apply_or_continue(case.installation, target=later, from_prepared_remote=True)
        edit = active["fleets"]["web-app"]["fleet"].encode()
        pending.write_bytes(edit)
        git_update.apply_or_continue(case.installation, target=later, from_prepared_remote=True)
    else:
        git_update.apply_or_continue(case.installation, target=target, update_intent="software")
    prepared = read_update(case.installation)
    assert prepared["publication_basis"] == hold["publication_basis"]
    assert prepared["request_id"] != hold["request_id"]
    done = case.run_job()
    assert git_update.healthy_done(done) and pending.read_bytes() == edit
    assert read_current_config(case.root, installation=case.installation)["fleets"] == active["fleets"]


@pytest.mark.parametrize("edit", [False, True])
def test_apply_requires_clean_frozen_files_and_goes_on_with_its_own_update(tmp_path, monkeypatch, capsys, edit):
    from contextlib import nullcontext
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    target, _ = _recorded_source(case, tmp_path)
    original = read_update(case.installation)
    runs = list(case.dispatches)
    manifest = case.root / "local/web-app/fleet.yaml"
    pending = manifest.read_bytes() + b"\n# pending during fetch\n"
    apply = dict(target=target, from_prepared_remote=True)
    if edit:
        fetch = git_update._fetch_prepared_target

        def change(*args, **kwargs):
            fetched = fetch(*args, **kwargs)
            manifest.write_bytes(pending)
            return fetched

        monkeypatch.setattr(git_update, "_fetch_prepared_target", change)
        with pytest.raises(UpdateError, match="config apply|pending|declarations"):
            git_update.apply_or_continue(case.installation, **apply)
        assert manifest.read_bytes() == pending and case.dispatches == runs
        assert read_update(case.installation)["request_id"] == original["request_id"]
        return
    git_update.apply_or_continue(case.installation, **apply)
    active = read_update(case.installation)
    case.job_state = "running"
    monkeypatch.setattr(git_update, "_fetch_prepared_target", lambda *a, **k: pytest.fail("refetched"))
    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_follow_progress", lambda *a, **k: pytest.fail("followed an explicit apply"))
        code, conflict = _settings_command(case, patch, capsys, "update")
        assert code == 7 and conflict["outcome"] == "conflict" and conflict["request_id"] == active["request_id"]
    for named in (target, None):
        for busy in (False, True):
            with UpdateStore(case.installation) if busy else nullcontext():
                answer = git_update.apply_or_continue(case.installation, target=named, from_prepared_remote=True)
                assert answer["job"]["dispatch"] == "attached" and answer["update"] == active
    case.job_state = "inactive"
    assert git_update.apply_or_continue(case.installation, **apply)["job"]["dispatch"] == "started"
    assert case.dispatches == runs + [active["request_id"]] * 2


def test_update_after_a_settled_owner_refusal_uses_the_published_settings(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from claudlobby.active_config import read_current_config
    from tests.test_team_run import _refused_mission
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    previous = read_current_config(case.root, installation=case.installation)
    refused = _refused_mission(SimpleNamespace(case=case, root=case.root), monkeypatch)
    assert git_update.settled_update(refused) and refused["publication_basis"]["publication"] == previous["fingerprint"]
    manifest = Path(previous["fleets"]["web-app"]["manifest"])
    pending = manifest.read_bytes() + b"\n# still pending\n"
    manifest.write_bytes(pending)
    target = case.add_target()
    monkeypatch.setattr(git_update, "_fetch_prepared_target", lambda *a, **kw: target)

    def finish(installation, args, **kwargs):
        case.run_job()
        return follow(installation, args, **kwargs)

    follow = git_update._follow_progress
    monkeypatch.setattr(git_update, "_follow_progress", finish)
    code, result = _settings_command(case, monkeypatch, capsys, "update")
    assert code == 0 and result["outcome"] == "updated" and result["revision"] == target, result
    assert manifest.read_bytes() == pending and result["pending_files"] == 1
    assert read_current_config(case.root, installation=case.installation)["fleets"] == previous["fleets"]


def test_worker_predating_restart_notices_checks_the_published_job_without_replay(tmp_path, monkeypatch, capsys):
    from claudlobby import update_entry, update_job
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    last, runs = read_update(case.installation), list(case.dispatches)
    monkeypatch.setattr(git_update, "_fetch_prepared_target", lambda *a, **kw: last["target"])

    def previous(store, **options):
        jobs, installation, _ = case._jobs(store)
        del jobs.observe_restart_notice, jobs.set_restart_notice
        return jobs, installation, object()  # the old adapter cannot inspect the new job

    # As with the other application stages in Case, use the installation's own native stand-in.
    monkeypatch.setattr(git_update, "_retained_job", previous)
    monkeypatch.setattr(git_update, "_installed_notice",
                        lambda store, record: update_entry._observe_notice(store, record, case.native))
    case.job_state = "running"
    with pytest.raises(UpdateError, match="inspect the original"):
        git_update.apply_or_continue(case.installation, from_prepared_remote=True)
    case.job_state = "inactive"
    for answer in (None, not last["restart_notice"]["on"]):
        with monkeypatch.context() as patch:
            patch.setattr(update_job, "observe_restart_notice", lambda *a: answer)
            code, refused = _settings_command(case, monkeypatch, capsys, "update")
            assert code == 6 and refused["reason"] == "notice_unverified"
    code, result = _settings_command(case, monkeypatch, capsys, "update")
    assert code == 0 and result["outcome"] == "current"
    assert read_update(case.installation) == last and case.dispatches == runs

    # A lost acknowledgment can only be recovered if the exact enrollment is already present.
    with UpdateStore(case.installation) as store:
        cut = store.load()
        cut["restart_notice"]["job"] = "failed: interrupted"
        store.save(cut)
    with monkeypatch.context() as patch:
        patch.setattr(update_job, "observe_restart_notice", lambda *a: not last["restart_notice"]["on"])
        with pytest.raises(UpdateError, match="restart notice"):
            git_update.apply_or_continue(case.installation, expected_request_id=last["request_id"])
        assert read_update(case.installation) == cut
    recovered = git_update.apply_or_continue(case.installation, expected_request_id=last["request_id"])
    assert recovered["dispatch"] == "notice_completed" and case.dispatches == runs
    assert recovered["update"]["request_id"] == last["request_id"]
    assert recovered["update"]["restart_notice"] == last["restart_notice"]


@pytest.mark.parametrize("signal_saved", [True, False])
def test_failed_worker_after_restore_can_be_verified_without_replay(tmp_path, monkeypatch, capsys, signal_saved):
    import signal
    from tests.test_update_addition import _computer, _start, _team
    from tests.test_update_apply_stays import _host_update

    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _start(case)
    runs = list(case.dispatches)

    def interrupt(store):
        assert git_update.healthy_done(store.load())
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    if signal_saved:
        with monkeypatch.context() as patch, pytest.raises(SystemExit) as ended:
            patch.setattr(git_update, "_finish", interrupt)
            git_update._run_native_update(case.installation)
        assert ended.value.code == 143
    else:
        # A kill after the finished write leaves no signal in the durable record.
        git_update._run_native_update(case.installation)
    case.job_state = "failed"
    saved = read_update(case.installation)
    request = saved["request_id"]
    assert saved["job_outcome"]["result"] == "finished"
    assert saved["runner_progress"].get("ended") == ("SIGTERM" if signal_saved else None)
    # One observation of a failed service never proves completion.
    now = git_update._point()
    observed = {"key": git_update._observation_key(saved), "state": "failed", "deadline": now["monotonic"]}
    assert git_update.progress_view(saved, observed, now)["state"] == "unknown"
    with pytest.raises(UpdateError, match="inspect the original"):
        git_update.apply_or_continue(case.installation, update_intent="settings")

    def reserve():
        raise InterruptedError("reached reservation")

    def edit():
        with UpdateStore(case.installation) as store:
            git_update._prepare_update_locked(store, target=saved["target"], reserve_mission=reserve)

    new_file = case.root / "local/second/fleet.yaml"
    addition = {str(new_file): next(iter(_team(case).values())).replace(b"web-app", b"second")}
    with pytest.raises(UpdateError, match="inspect the original"):
        _start(case, addition)
    with pytest.raises(UpdateError, match="inspect the original"):
        edit()
    assert not new_file.exists() and read_update(case.installation) == saved and case.dispatches == runs
    case.job_state = "inactive"
    with pytest.raises(InterruptedError, match="reached reservation"):
        edit()
    case.job_state = "failed"
    frame = git_update._read_progress(case.installation, request)
    assert frame["next"] == "continue"
    message, code = git_update._last_words(case.installation, frame, None)
    advice = message.partition("claudlobby host update ")[2].split()
    assert code == 6 and advice == ["continue", "--expected-request", request]
    code, out, _ = _host_update(monkeypatch, capsys, case, *advice)
    assert code == 0 and "Verified the installed revision" in out
    verified = read_update(case.installation)
    assert verified.pop("completion_verified")["attempt"] == saved["job_outcome"]["attempt"]
    assert verified == saved and case.dispatches == runs
    assert git_update._read_progress(case.installation, request)["state"] == "healthy"
    _recorded_source(case, tmp_path)
    assert git_update.apply_or_continue(case.installation, target=saved["target"], update_intent="software")[
        "dispatch"] == "nothing_to_do"
    assert case.dispatches == runs
    with pytest.raises(InterruptedError, match="reached reservation"):
        edit()
    assert _start(case, addition)["job"]["dispatch"] == "started"


def test_one_command_updates_only_tested_software_and_never_replays(tmp_path, monkeypatch, capsys):
    import re
    from uuid import uuid4
    import yaml
    from claudlobby.active_config import read_current_config
    from tests.test_package_resources import _run

    from tests.test_update_addition import _computer, _start
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _start(case)

    monkeypatch.setattr(git_update, "_STAY_LOOKS", 1)

    assert git_update.healthy_done(git_update._run_native_update(case.installation))
    before = read_current_config(case.root, installation=case.installation)
    manifest = Path(before["fleets"]["web-app"]["manifest"])
    pending = yaml.safe_load(manifest.read_bytes())
    bots = pending["fleet"]["bots"]
    bots["engineer"]["model"] = "haiku"
    bots["lead"]["guardrails"] = ["no-push-main"]
    edit = yaml.safe_dump(pending).encode()
    manifest.write_bytes(edit)
    runs = list(case.dispatches)
    previous = read_update(case.installation)
    target, raw = _recorded_source(case, tmp_path)
    receipt = dict(json.loads(raw), ref="refs/heads/later")
    (case.installation.directory / "preparation.json").write_text(json.dumps(receipt))
    remote = Path(receipt["remote"])

    def run(*args):
        return _settings_command(case, monkeypatch, capsys, *(args or ("update",)))

    # A custom branch tip and a missing tested pointer are not reviewed releases.
    assert run()[0] == 6
    monkeypatch.setattr(git_update, "_OWN_SOURCE", re.compile(re.escape(str(remote))))
    assert run()[0] == 6

    def pointer(revision):
        (remote / "version").write_text(revision + "\n")
        _run(["git", "add", "version"], remote)
        _run(["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
              "commit", "-qm", "Name tested release"], remote)

    _run(["git", "checkout", "-qb", "tested"], remote)
    pointer(before["revision"])
    with monkeypatch.context() as patch:
        from claudlobby import update_job
        patch.setattr(update_job, "observe_restart_notice", lambda *a: None)
        assert run()[1]["reason"] == "notice_unverified"
    code, current = run()
    assert code == 0 and current["outcome"] == "current" and current["revision"] == before["revision"]
    assert current["pending_files"] == 1 and current["intent"] == "software"
    assert read_update(case.installation) == previous and case.dispatches == runs
    # A crash after DONE but before the job saves its outcome cannot mean current.
    with UpdateStore(case.installation) as store:
        unfinished = store.load()
        unfinished["job_dispatch"]["state"] = "entered"
        unfinished.pop("job_outcome")
        unfinished["runner_progress"].pop("outcome")
        store.save(unfinished)
    assert run()[0] == 6
    # Neither a settings proposal (even if later declined), nor the clean
    # explicit command can replace the only evidence of the original worker.
    with pytest.raises(UpdateError, match="previous update outcome"):
        git_update.apply_or_continue(case.installation, update_intent="settings")
    manifest.write_bytes(before["fleets"]["web-app"]["fleet"].encode())
    with pytest.raises(UpdateError, match="previous update outcome"):
        git_update.apply_or_continue(case.installation, target=target, from_prepared_remote=True)
    manifest.write_bytes(edit)
    assert read_update(case.installation) == unfinished and case.dispatches == runs
    # Reviewed edits and additions cannot displace the same uncertain predecessor.
    with UpdateStore(case.installation) as store, pytest.raises(UpdateError, match="previous update outcome"):
        git_update._prepare_update_locked(store, target=before["revision"],
                                         reserve_mission=lambda: pytest.fail("reserved over missing outcome"))
    with pytest.raises(UpdateError, match="previous update outcome"):
        _start(case)
    assert read_update(case.installation) == unfinished and case.dispatches == runs
    # Recover only the original completed publication. No new dispatch or replay.
    original = unfinished["request_id"]
    with monkeypatch.context() as patch:
        patch.setattr(update_job, "observe_restart_notice", lambda *a: None)
        with pytest.raises(UpdateError, match="notice"):
            git_update.apply_or_continue(case.installation, expected_request_id=original)
        assert read_update(case.installation) == unfinished
    assert git_update._read_progress(case.installation, original)["next"] == "continue"
    result = git_update.apply_or_continue(case.installation, expected_request_id=original)
    assert result["dispatch"] == "completion_verified"
    reconciled = read_update(case.installation)
    assert reconciled["request_id"] == original and reconciled["consumers"] == unfinished["consumers"]
    assert not reconciled.get("job_outcome") and case.dispatches == runs
    assert run()[1]["outcome"] == "current"
    # An enrolled bot that was already down has no deliberate stop evidence.
    engineer = next(key for key, row in previous["consumers"].items()
                    if row["intent"]["declaration"].get("bot") == "engineer" and row["intent"]["bot_binding"])
    case.native.states[engineer] = "enabled loaded inactive"
    pointer(target)
    with pytest.raises(UpdateError, match="config apply"):
        git_update.apply_or_continue(case.installation, target=target, from_prepared_remote=True)
    assert case.dispatches == runs and manifest.read_bytes() == edit

    submit = git_update._run_dispatched

    def replaced(installation, dispatch, request):
        original = submit(installation, dispatch, request)["update"]
        replacement = dict(original, request_id=str(uuid4()))
        patch.setattr(git_update, "read_update", lambda *_a, **_k: replacement)
        git_update._require_expected_request(replacement, request)

    def disconnect(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_run_dispatched", replaced)
        patch.setattr(git_update, "_follow_progress", lambda *_a, **_k: pytest.fail("followed replacement"))
        code, conflict = run()
        assert code == 7 and conflict["request_id"] == case.dispatches[-1]
    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_follow_progress", disconnect)
        code, started = run()
    assert code == 130 and started["request_id"] and started["next"] == "inspect"
    request = started["request_id"]
    assert case.dispatches == runs + [request]
    assert read_update(case.installation)["target"] == target
    pointer("0" * 40)
    follow = git_update._follow_progress

    def finish(installation, args, **kwargs):
        assert args.expected_request == request
        # The independently started worker reads its own Installation instance.
        assert installation.directory == case.installation.directory
        assert git_update.healthy_done(git_update._run_native_update(case.installation))
        return follow(installation, args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_fetch_prepared_target", lambda *a, **kw: pytest.fail("refetched"))
        patch.setattr(git_update, "_follow_progress", finish)
        code, completed = run()
    assert code == 0 and completed["outcome"] == "updated", completed
    assert completed["request_id"] == request and completed["revision"] == target
    assert completed["pending_files"] == 1 and completed["settings"] == "preserved"
    assert read_update(case.installation)["consumers"][engineer]["intent"]["disposition"] == "stopped"
    assert completed["sessions"]["stopped"] == 0 and completed["sessions"]["unknown"] >= 1
    assert set(completed["sessions"]) == {"resumed", "stopped", "unknown"}
    assert "restored" in completed["schedules"]
    assert run()[0] == 6  # unverified selection cannot report current
    pointer(before["revision"])
    assert run()[1]["outcome"] == "current"  # tested pointer behind the installed release
    assert read_current_config(case.root, installation=case.installation)["fleets"] == before["fleets"]
    assert manifest.read_bytes() == edit and case.dispatches == runs + [request]


def test_failed_retirement_does_not_replace_the_finished_workers_outcome(tmp_path, monkeypatch):
    from tests.test_update_addition import _computer, _start, _team

    """A refused cleanup and a lost reply both leave the same completed worker verifiable."""
    stage = git_update._application_stage
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _start(case)
    case.run_job()
    saved = read_update(case.installation)
    runs = list(case.dispatches)
    new_file = case.root / "local/second/fleet.yaml"
    addition = {str(new_file): next(iter(_team(case).values())).replace(b"web-app", b"second")}
    render = case.root / "state/update-work/render"
    foreign = render / "extra"
    foreign.write_bytes(b"leave this alone")

    def retire(store, name, **options):
        if name != "retire-render":
            return case.stage(store, name, **options)
        return stage(store, name, python=case.python, **options)

    def run(store, name, command, **kwargs):
        # Run the application in process, retaining the coordinator's real error handling.
        retry = store.load().get("render_retirement")
        try:
            case._stage(store, name)
        except UpdateError as exc:
            return subprocess.CompletedProcess(command, 1, "", str(exc))
        if not retry:
            raise subprocess.TimeoutExpired(command, 1200)
        return subprocess.CompletedProcess(command, 0, "", "")

    with monkeypatch.context() as patch:
        patch.setattr(git_update, "_application_stage", retire)
        patch.setattr(git_update, "_run_stage", run)
        with pytest.raises(UpdateError, match="retire-render"):
            _start(case, addition)
        assert foreign.read_bytes() == b"leave this alone" and not new_file.exists()
        assert case.dispatches == runs
        assert read_update(case.installation) == saved
        foreign.unlink()
        with pytest.raises(UpdateError, match="retire-render interrupted"):
            _start(case, addition)
        retired = read_update(case.installation)
        assert retired.pop("render_retirement")["fingerprint"] == saved["config_fingerprint"]
        assert retired.pop("retired_basis")["request_id"] == saved["request_id"]
        assert retired == saved and not render.exists() and not new_file.exists()
        assert case.dispatches == runs
        assert _start(case, addition)["job"]["dispatch"] == "started"
    assert case.dispatches[:-1] == runs and new_file.read_bytes() == addition[str(new_file)]
