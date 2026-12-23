"""A new installation's first team: a preparation that was refused is only prepared by the next `continue`."""

from __future__ import annotations

from pathlib import Path

import pytest

from claudlobby import git_update as updater, update_operation
from claudlobby.git_update import UpdateError, UpdateStore, read_update, status_view
from tests.no_team_start import Case
from tests.test_update_addition import _team

CONTINUE = "claudlobby host update continue"


def _new(tmp_path, monkeypatch):
    """A new computer with a first team's file in place, and what `fleet setup --plan-only` runs."""
    home = tmp_path / "home"
    (home / "project").mkdir(parents=True)
    (home / "account").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)
    case = Case(tmp_path, monkeypatch)
    (name, content), = _team(case).items()
    Path(name).parent.mkdir(parents=True)
    Path(name).write_bytes(content)

    def prepare():
        with UpdateStore(case.installation) as store:
            return updater._prepare_update_locked(store, target=case.target, prepare_only=True,
                                                  initialization={**case.scope, "manifests": [name]})
    return case, prepare


def _refuse(patch):
    def refused(*_args, **_kwargs):
        raise UpdateError("the last check refused")
    patch.setattr(update_operation, "prepare_publication", refused)


def _team_runs(case):
    assert case.run_job()["phase"] == "done"
    assert all(case.native.states[f"com.claudlobby.web-app.{bot}.service"].endswith(" active")
               for bot in ("lead", "engineer", "reviewer"))


def test_a_refused_first_team_is_prepared_by_continue_and_started_by_the_next(tmp_path, monkeypatch):
    case, prepare = _new(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        _refuse(patch)
        with pytest.raises(UpdateError, match="the last check refused"):
            prepare()
        # While the cause lasts, it says so again and nothing starts.
        with pytest.raises(UpdateError, match="the last check refused"):
            updater.apply_or_continue(case.installation)
    assert read_update(case.installation)["phase"] == "prepare" and case.dispatches == []
    first = updater.apply_or_continue(case.installation)
    assert first["dispatch"] == "prepared" and first["message"].startswith("The team is prepared, not started.")
    assert f"run {CONTINUE} again" in first["message"] and case.dispatches == []
    # A person who comes back later reads the same.
    assert status_view(read_update(case.installation))["prepared"] == {
        "message": "The team is prepared, not started.", "next": CONTINUE}
    updater.apply_or_continue(case.installation)
    assert len(case.dispatches) == 1
    assert "prepared" not in status_view(read_update(case.installation))
    _team_runs(case)


@pytest.mark.parametrize("ended", ["render refused", "prepared, then cut off"])
def test_a_preparation_that_ended_early_is_told_before_it_can_start(tmp_path, monkeypatch, ended):
    case, prepare = _new(tmp_path, monkeypatch)
    name = "prepare_candidate_render" if ended == "render refused" else "prepare_application_operation"
    real = getattr(updater, name)

    def cut(store, **kwargs):
        if ended != "render refused":
            real(store, **kwargs)  # the stage finished its work; the command that ran it did not
            updater._keep_stage_error(store, store.load(), "prepare", "timed out\n")
        raise UpdateError("ended early")
    with monkeypatch.context() as patch:
        patch.setattr(updater, name, cut)
        with pytest.raises(UpdateError, match="ended early"):
            prepare()
    assert read_update(case.installation)["phase"] == ("prepare" if ended == "render refused" else "quiesce")
    assert updater.apply_or_continue(case.installation)["dispatch"] == "prepared" and case.dispatches == []
    status = status_view(read_update(case.installation))
    assert status["prepared"]["next"] == CONTINUE and "stopped" not in status
    updater.apply_or_continue(case.installation)
    assert len(case.dispatches) == 1


def test_the_reason_the_stage_kept_is_told_again(tmp_path, monkeypatch):
    case, prepare = _new(tmp_path, monkeypatch)

    def refused(store, **_options):
        updater._keep_stage_error(store, store.load(), "prepare", "Traceback\nno room to keep the earlier files\n")
        raise UpdateError("application stage prepare refused; continue the retained operation")
    with monkeypatch.context() as patch:
        patch.setattr(updater, "prepare_application_operation", refused)
        with pytest.raises(UpdateError):
            prepare()
        stopped = status_view(read_update(case.installation))["stopped"]
        assert "no room to keep the earlier files" in stopped["message"] and stopped["next"] == CONTINUE
        with pytest.raises(UpdateError, match="nothing has started: no room to keep the earlier files"):
            updater.apply_or_continue(case.installation)

    def moved(*_args, **_kwargs):
        raise UpdateError("requires the unchanged current checkout")
    # Another cause is told as it is now, not as the reason still on record.
    monkeypatch.setattr(updater, "prepare_application_operation", moved)
    with pytest.raises(UpdateError, match="^requires the unchanged current checkout"):
        updater.apply_or_continue(case.installation)
    assert case.dispatches == []


def test_a_prepared_first_team_is_started_by_one_continue(tmp_path, monkeypatch):
    """The documented route: `fleet setup --plan-only`, a review, then `host update continue`."""
    case, prepare = _new(tmp_path, monkeypatch)
    prepare()
    assert status_view(read_update(case.installation))["prepared"]["next"] == CONTINUE and case.dispatches == []
    updater.apply_or_continue(case.installation)
    assert len(case.dispatches) == 1
    _team_runs(case)


def test_a_start_with_no_team_still_finishes_with_one_continue(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        _refuse(patch)
        with pytest.raises(UpdateError, match="the last check refused"):
            case.start()
    updater.apply_or_continue(case.installation)
    assert len(case.dispatches) == 1 and case.run_job()["phase"] == "done"


def test_a_scan_switched_off_once_the_render_is_frozen_never_strands_the_first_team(tmp_path, monkeypatch):
    """PLANE_EMIT_ENABLED=0 is the next update's from there on (#3401). An addition cut off there is cleared instead."""
    case, prepare = _new(tmp_path, monkeypatch)
    level, finalize = case.root / ".env", UpdateStore.finalize_prepare

    def switched_off(*args, **kwargs):
        finalize(*args, **kwargs)
        level.write_text("export PLANE_EMIT_ENABLED=0\n")
        raise InterruptedError("cut")
    with monkeypatch.context() as patch:
        patch.setattr(UpdateStore, "finalize_prepare", switched_off)
        with pytest.raises(InterruptedError, match="cut"):
            prepare()
    record = read_update(case.installation)
    assert (record["phase"], record["finalized"]) == ("prepare", True)
    assert updater.apply_or_continue(case.installation)["dispatch"] == "prepared" and case.dispatches == []
    updater.apply_or_continue(case.installation)
    _team_runs(case)
    assert level.exists()
