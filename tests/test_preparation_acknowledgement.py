"""A failed process return must not strand a committed preparation."""

import json
import subprocess

import pytest

from claudlobby import git_update
from tests.no_team_start import Case


@pytest.mark.parametrize("failure", ["exit", "timeout"])
@pytest.mark.parametrize("deny_once", [False, True])
def test_retry_preparation_after_it_saved_quiesce(tmp_path, monkeypatch, failure, deny_once):
    wrapper = git_update._application_stage
    case = Case(tmp_path, monkeypatch, owner="on")
    case.start()
    target = case.add_target()
    attempts = []
    refuse_authorization = False

    def application_stage(store, stage, **kwargs):
        if stage in {"authorize", "prepare"}:
            return wrapper(store, stage, python=case.python, **kwargs)
        return case.stage(store, stage, **kwargs)

    def run_stage(store, stage, command, **kwargs):
        if stage == "authorize":
            if refuse_authorization:
                return subprocess.CompletedProcess(command, 1, "", "operator unavailable")
            return subprocess.CompletedProcess(command, 0, json.dumps(case.stage(store, stage)), "")
        assert stage == "prepare"
        attempts.append(store.load()["phase"])
        case.stage(store, stage)
        assert store.load()["phase"] == "quiesce"
        if len(attempts) <= 2:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 1)
            return subprocess.CompletedProcess(command, 1, "", "process exited after saving preparation")
        return subprocess.CompletedProcess(command, 0, "", "")

    # Use the stable parent's real error and success handling around the
    # in-process stage. Lose the first return and its first retry.
    monkeypatch.setattr(git_update, "_application_stage", application_stage)
    monkeypatch.setattr(git_update, "_run_stage", run_stage)
    with pytest.raises(git_update.UpdateError, match="application stage prepare"):
        git_update.apply_or_continue(case.installation, target=target)
    pending = git_update.read_update(case.installation)
    request = pending["request_id"]
    assert pending["stage_error"]["stage"] == "prepare" and pending["phase"] == "quiesce"
    assert "job_dispatch" not in pending and not pending["maintenance"]

    if deny_once:
        # Authorization can overwrite the prior diagnostic. No stage may run
        # on that attempt, and the next authorized retry must still confirm.
        refuse_authorization = True
        with pytest.raises(git_update.UpdateError, match="application stage authorize"):
            git_update.apply_or_continue(case.installation, expected_request_id=request)
        assert git_update.read_update(case.installation)["stage_error"]["stage"] == "authorize"
        assert attempts == ["prepare"] and request not in case.dispatches
        refuse_authorization = False
    with pytest.raises(git_update.UpdateError, match="application stage prepare"):
        git_update.apply_or_continue(case.installation, expected_request_id=request)
    assert git_update.read_update(case.installation) == pending
    assert request not in case.dispatches

    case.trace.clear()
    resumed = git_update.apply_or_continue(case.installation, expected_request_id=request)["update"]
    assert attempts == ["prepare", "quiesce", "quiesce"] and "render" not in case.trace
    assert "stage_error" not in resumed
    for key in ("request_id", "config_fingerprint", "consumers", "scope"):
        assert resumed[key] == pending[key]
    done = case.run_job()
    assert git_update.healthy_done(done) and case.installation.preflight() == target
    assert case.dispatches.count(request) == 1
