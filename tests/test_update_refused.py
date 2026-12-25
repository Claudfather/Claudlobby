"""An ordinary update that its own preparation refuses closes itself; one that was only cut off waits (#2733).

A refused update used to stay on record. `host update continue` then gave the same refusal, and every other update
waited behind it, the one with the repair included.
"""

from __future__ import annotations

import re
import subprocess

import pytest

from claudlobby import git_update as updater, update_entry
from claudlobby.git_update import UpdateStore, read_update
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _add, _add_bot, _config, _in_use
from tests.test_update_changed_file import _Cut, _closed, _running, _view

WHY = "the team's file names no such voice"
STEPS = ["dependencies", "render", "prepare"]
ENDS = {"stopped by a signal": -9, "out of time": None}


def _fails(patch, step, *, code=6, said=WHY, times=1):
    """`step` ends badly as the real one does: `code` is its process's exit, or None for one that ran out of time."""
    left = [times]
    if code is None:
        cause = subprocess.TimeoutExpired(["python3"], 1200, stderr=b"")
    else:
        cause = subprocess.CalledProcessError(code, ["python3"], stderr=f"Traceback\n{said}\n")

    def due():
        left[0] -= 1
        return left[0] >= 0
    if step == "dependencies":
        real = UpdateStore.prepare_dependencies

        def prepare(store, **options):
            if due():
                raise updater.UpdateError("dependency preparation or rebuild refused; current progress retained"
                                          ) from cause
            return real(store, **options)
        patch.setattr(UpdateStore, "prepare_dependencies", prepare)
        return
    stage = updater._application_stage

    def running(store, name, **options):
        if name != step or not due():
            return stage(store, name, **options)
        kept, end = ((updater._interruption(cause, name), "interrupted; continue the same operation") if code is None
                     else (cause.stderr, "refused; continue the retained operation"))
        updater._keep_stage_error(store, store.load(), name, kept)
        raise updater.UpdateError(f"application stage {name} {end}") from cause
    patch.setattr(updater, "_application_stage", running)


def _refused(case, target=None, **options):
    with pytest.raises(updater.UpdateError) as caught:
        updater.apply_or_continue(case.installation, target=target, **options)
    return str(caught.value)


def _words(target, why=WHY):
    return (f"The update to {target} was refused while it was being prepared: {why}. Nothing was stopped, and the "
            "update was closed.")


def _cut_off(tmp_path, monkeypatch, step="render", code=-9):
    """A computer in use whose update ended from outside while it was being prepared."""
    case = _in_use(tmp_path, monkeypatch)
    before, later = read_update(case.installation), case.add_target()
    with monkeypatch.context() as patch:
        _fails(patch, step, code=code)
        said = _refused(case, later)
    return case, before, later, said


@pytest.mark.parametrize("step", STEPS)
def test_a_refused_update_closes_itself_and_the_next_one_goes_in(tmp_path, monkeypatch, step):
    case = _in_use(tmp_path, monkeypatch)
    before, config, states = read_update(case.installation), _config(case), dict(case.native.states)
    later, runs = case.add_target(), len(case.dispatches)
    why = f"python3 exited 6: {WHY}" if step == "dependencies" else WHY
    with monkeypatch.context() as patch:
        _fails(patch, step, times=9)
        for _ in range(2):  # the cause still stands: the same answer, and nothing in the way of the next call
            assert _refused(case, later) == _words(later, why) + " Once that is put right, run host update apply."
            _closed(case, before)
    assert _config(case) == config and case.native.states == states and len(case.dispatches) == runs
    # Nobody has to have read the terminal: status says it until the next update.
    said = _view(case)["closed"]["message"]
    assert re.fullmatch(r"A later update was closed at \S+Z: "
                        + re.escape(_words(later, why)) + " Once that is put right, run host update apply[.]", said)
    went_on = updater.apply_or_continue(case.installation)
    assert (went_on["dispatch"], went_on["message"]) == ("nothing_pending", said)
    # The repair is a later version.
    assert case.update(repaired := case.add_target("The repair"))["phase"] == "done"
    assert read_update(case.installation)["target"] == repaired and _running(case) and "closed" not in _view(case)


def test_a_refusal_when_an_update_goes_on_closes_it_too(tmp_path, monkeypatch):
    case, before, later, _ = _cut_off(tmp_path, monkeypatch)
    _fails(monkeypatch, "prepare")
    assert _refused(case).startswith(_words(later))
    _closed(case, before)


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("end", ENDS)
def test_an_update_that_was_cut_off_is_not_closed_and_continue_goes_on(tmp_path, monkeypatch, step, end):
    case, before, later, said = _cut_off(tmp_path, monkeypatch, step, ENDS[end])
    record = read_update(case.installation)
    assert (record["target"], record["phase"]) == (later, "prepare") and "closed" not in said
    assert not (case.root / "state/closed-updates").exists()
    assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
    done = case.run_job()
    assert (done["request_id"], done["phase"], done["health_errors"]) == (record["request_id"], "done", {})


def test_another_commit_closes_one_that_was_cut_off_and_starts(tmp_path, monkeypatch, capsys):
    case, _, later, _ = _cut_off(tmp_path, monkeypatch, "prepare")
    stood, other = read_update(case.installation)["request_id"], case.add_target("Another")
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda installation, asked: asked)
    result = updater.apply_or_continue(case.installation, target=other, from_prepared_remote=True)
    assert result["job"] == {"dispatch": "started"}
    done = case.run_job()
    assert (done["target"], done["phase"], done["health_errors"]) == (other, "done", {}) and done["request_id"] != stood
    assert f"The stopped update to {later} is closed." in capsys.readouterr().err
    # The closed one still answers for itself.
    assert re.fullmatch(f"Update {stood} was closed at \\S+Z: The update to {later} was still being prepared when "
                        "another one was asked for[.] Nothing was stopped, and the update was closed[.] Run host "
                        "update apply to start again[.]", _refused(case, expected_request_id=stood))


def test_the_same_commit_goes_on_with_the_one_that_was_cut_off(tmp_path, monkeypatch):
    case, _, later, _ = _cut_off(tmp_path, monkeypatch)
    stood = read_update(case.installation)["request_id"]
    assert updater.apply_or_continue(case.installation, target=later)["update"]["request_id"] == stood
    assert case.run_job()["phase"] == "done" and not (case.root / "state/closed-updates").exists()


@pytest.mark.parametrize("wrong", ["older version", "operator", "source"])
def test_another_commit_that_cannot_go_in_closes_nothing(tmp_path, monkeypatch, wrong):
    case, _, _, _ = _cut_off(tmp_path, monkeypatch)
    stood, other = read_update(case.installation)["request_id"], case.add_target("Another")

    def no(*_args, **_options):
        raise updater.UpdateError("not now")
    if wrong == "older version":
        other = updater._git(case.installation, "rev-parse", "HEAD~1").stdout.decode().strip()
    else:
        monkeypatch.setattr(updater, "_authorize_operator" if wrong == "operator" else "_fetch_prepared_target", no)
    said = _refused(case, other, from_prepared_remote=wrong == "source")
    assert said == ("target is not a fast-forward of the managed checkout" if wrong == "older version" else "not now")
    assert read_update(case.installation)["request_id"] == stood and not (case.root / "state/closed-updates").exists()


@pytest.mark.parametrize("kind", ["team", "bot"])
def test_an_addition_is_cleared_as_before_and_leaves_no_closed_update(tmp_path, monkeypatch, kind):
    case = _in_use(tmp_path, monkeypatch)
    before = read_update(case.installation)
    with monkeypatch.context() as patch:
        _fails(patch, "prepare")
        with pytest.raises(Exception, match=re.escape(WHY)):
            _add(case, kind)
    _closed(case, before)
    assert not (case.root / "state/closed-updates").exists() and "closed" not in _view(case)


CUTS = {"closed file": (updater, "_write", lambda *args: args[0].parent.name == "closed-updates"),
        "render": (update_entry, "_retire_unconsented_render", lambda *args: True),
        "checkout": (updater, "_discard_candidate_checkout", lambda *args: True)}


@pytest.mark.parametrize("cut", CUTS)
@pytest.mark.parametrize("step", STEPS)
def test_a_closing_that_was_cut_is_finished_by_the_next_call(tmp_path, monkeypatch, step, cut):
    case = _in_use(tmp_path, monkeypatch)
    before, later = read_update(case.installation), case.add_target()
    owner, name, when = CUTS[cut]
    real = getattr(owner, name)

    def dying(*args, **options):
        result = real(*args, **options)
        if (case.root / "state/closed-updates").exists() and when(*args):
            raise _Cut(name)
        return result
    with monkeypatch.context() as patch:
        _fails(patch, step)
        patch.setattr(owner, name, dying)
        with pytest.raises(_Cut):
            updater.apply_or_continue(case.installation, target=later)
    assert _view(case)["stopped"]["message"].endswith("was closed. Run host update continue to finish closing it.")
    finished = updater.apply_or_continue(case.installation)
    assert finished["dispatch"] == "closed" and finished["update"]["request_id"] == before["request_id"]
    assert finished["message"].endswith("was closed. Once that is put right, run host update apply.")
    _closed(case, before)
    assert case.update(later)["phase"] == "done" and _running(case)


def test_a_closing_that_fails_still_says_why_the_update_was_refused(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before, later = read_update(case.installation), case.add_target()

    def full(*_args):
        raise OSError("No space left on device")
    with monkeypatch.context() as patch:
        _fails(patch, "prepare")
        patch.setattr(updater, "_discard_candidate_checkout", full)
        assert _refused(case, later) == _words(later) + " Run host update continue to finish closing it."
    assert updater.apply_or_continue(case.installation)["dispatch"] == "closed"
    _closed(case, before)


def test_an_update_whose_replaced_record_was_not_kept_waits_as_before(tmp_path, monkeypatch):
    """Prepared by an updater from before this one."""
    case, _, later, _ = _cut_off(tmp_path, monkeypatch)
    stood = read_update(case.installation)["request_id"]
    updater.replaced_record(UpdateStore(case.installation), stood).unlink()
    assert _refused(case, case.add_target("Another")) == "continue the existing frozen target before requesting another"
    with monkeypatch.context() as patch:
        _fails(patch, "prepare")
        assert _refused(case) == (f"The update stopped during prepare: {WHY}. Once that is put right, run host update "
                                  "continue.")
    assert read_update(case.installation)["request_id"] == stood
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done"


def test_a_long_reason_leaves_room_for_the_way_on_and_no_key_is_kept(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    later = case.add_target()
    with monkeypatch.context() as patch:
        _fails(patch, "render", said=f"{case.root}/fleet.yaml: MADE_UP_TOKEN=abcdefghijklmnop123 " + "too long " * 120)
        said = _refused(case, later)
    assert updater.error_line(updater.UpdateError(said)) == said
    assert said.endswith(" Nothing was stopped, and the update was closed. Once that is put right, run host update "
                         "apply.")
    kept = next((case.root / "state/closed-updates").iterdir()).read_text()
    for text in (said, kept):
        assert "abcdefghijklmnop123" not in text and str(case.root) not in text and "<data root>/fleet.yaml" in text


def test_a_team_can_be_added_after_a_refused_update(tmp_path, monkeypatch):
    """The refused one used to hold this back as well."""
    case = _in_use(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        _fails(patch, "render")
        _refused(case, case.add_target())
    _add_bot(case)
    assert case.run_job()["phase"] == "done"
