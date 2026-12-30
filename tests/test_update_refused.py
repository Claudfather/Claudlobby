"""An ordinary update that its own preparation refuses closes itself; one that was only cut off waits (#2733).

A refused update used to stay on record. `host update continue` then gave the same refusal, and every other update
waited behind it, the one with the repair included.
"""

from __future__ import annotations

import re
import subprocess

import pytest
import yaml

from claudlobby import git_update as updater, update_entry
from claudlobby.git_update import UpdateStore, read_update
from tests.prepared_computer import put_back, saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _config, _in_use
from tests.test_update_changed_file import _Cut, _closed, _running, _view

_RECORDING_STAGE = updater._application_stage  # as written, before any test stands another in for it
WHY = "the team's file names no such voice"
AGAIN = " Once that is put right, run host update apply."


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


def _cut_off(monkeypatch):
    """A computer in use whose update ended from outside at its render, the last update before it and the commit it was
    to bring; put back from a copy."""
    case = put_back("cut off", lambda _folder, patch: _cutting_off(patch), monkeypatch)
    return case, *case.stopped


def _cutting_off(monkeypatch):
    case = _in_use(None, monkeypatch)
    before, later = read_update(case.installation), case.add_target()
    _cut(case, later, "render", -9)
    case.stopped = [before, later]
    return case


def _cut(case, target, step, code):
    with pytest.MonkeyPatch.context() as patch:
        _fails(patch, step, code=code)
        said = _refused(case, target)
    record = read_update(case.installation)
    assert (record["target"], record["phase"]) == (target, "prepare") and "closed" not in said
    assert not (case.root / "state/closed-updates").exists()
    return record


@pytest.mark.parametrize("step", ["dependencies", "render"])
def test_a_refused_update_closes_itself_and_status_says_so(tmp_path, monkeypatch, step):
    case = _in_use(tmp_path, monkeypatch)
    before, config, states = read_update(case.installation), _config(case), dict(case.native.states)
    later, runs = case.add_target(), len(case.dispatches)
    why = f"python3 exited 6: {WHY}" if step == "dependencies" else WHY
    _fails(monkeypatch, step)
    assert _refused(case, later) == _words(later, why) + AGAIN
    _closed(case, before)
    assert _config(case) == config and case.native.states == states and len(case.dispatches) == runs
    # Nobody has to have read the terminal: status says it until the next update.
    said = _view(case)["closed"]["message"]
    assert re.fullmatch(r"A later update was closed at \S+Z: " + re.escape(_words(later, why) + AGAIN), said)
    went_on = updater.apply_or_continue(case.installation)
    assert (went_on["dispatch"], went_on["message"]) == ("nothing_pending", said)


def test_the_repair_goes_in_as_a_later_version(tmp_path, monkeypatch):
    """The whole way: the last step of the preparation refuses, once more as long as the cause stands, and then not."""
    case = _in_use(tmp_path, monkeypatch)
    before, later = read_update(case.installation), case.add_target()
    with monkeypatch.context() as patch:
        _fails(patch, "prepare", times=2)
        for _ in range(2):
            assert _refused(case, later) == _words(later) + AGAIN
            _closed(case, before)
    assert case.update(repaired := case.add_target("The repair"))["phase"] == "done"
    assert read_update(case.installation)["target"] == repaired and _running(case) and "closed" not in _view(case)


def test_enrolled_update_can_be_replaced_before_its_first_review(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    directory = case.root / "state/canary-promotion"
    directory.mkdir(mode=0o700)
    runs = list(case.dispatches)
    broken = case.add_target()
    _fails(monkeypatch, "render")
    assert WHY in _refused(case, broken)
    failed = read_update(case.installation)
    assert failed["target"] == broken and "awaiting_review" not in failed
    directory.rmdir()
    repair = case.add_target("The repair")
    assert "canary approval" in _refused(case, repair)
    held = read_update(case.installation)
    assert held["target"] == repair and held["request_id"] != failed["request_id"]
    assert held["awaiting_review"] == held["candidate_render"] and held["promotion"] is None
    assert "was closed" in _refused(case, expected_request_id=failed["request_id"])
    assert case.dispatches == runs and _running(case)


def test_a_refusal_when_an_update_goes_on_closes_it_too(monkeypatch):
    case, before, later = _cut_off(monkeypatch)
    _fails(monkeypatch, "render")
    assert _refused(case) == _words(later) + AGAIN
    _closed(case, before)


@pytest.mark.parametrize("step, code", [("dependencies", None), ("prepare", -9)], ids=["out of time", "by a signal"])
def test_an_update_that_was_cut_off_is_not_closed_and_continue_goes_on(tmp_path, monkeypatch, step, code):
    case = _in_use(tmp_path, monkeypatch)
    stood = _cut(case, case.add_target(), step, code)
    result = updater.apply_or_continue(case.installation)
    assert result["job"] == {"dispatch": "started"} and result["update"]["request_id"] == stood["request_id"]


def test_the_same_commit_goes_on_with_the_one_that_was_cut_off(monkeypatch):
    case, _, later = _cut_off(monkeypatch)
    stood = read_update(case.installation)["request_id"]
    assert updater.apply_or_continue(case.installation, target=later)["update"]["request_id"] == stood
    done = case.run_job()
    assert (done["request_id"], done["phase"], done["health_errors"]) == (stood, "done", {})
    assert not (case.root / "state/closed-updates").exists()


def test_another_commit_closes_one_that_was_cut_off_and_starts(tmp_path, monkeypatch, capsys):
    from tests.test_update_operation import _recorded_source, _switched_team

    case, _ = _switched_team(tmp_path, monkeypatch)
    _recorded_source(case, tmp_path)
    later = case.add_target()
    _cut(case, later, "render", -9)
    stood, other = read_update(case.installation)["request_id"], case.add_target("Another")
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda installation, asked: asked)
    result = updater.apply_or_continue(case.installation, target=other, from_prepared_remote=True)
    assert result["job"] == {"dispatch": "started"}
    record = read_update(case.installation)
    assert "update_intent" not in record and record["require_clean"] is True
    assert (record["target"], record["phase"]) == (other, "quiesce") and record["request_id"] != stood
    assert f"The stopped update to {later} is closed." in capsys.readouterr().err
    # The closed one still answers for itself.
    assert re.fullmatch(f"Update {stood} was closed at \\S+Z: The update to {later} was still being prepared when "
                        "another one was asked for[.] Nothing was stopped, and the update was closed[.] Run host "
                        "update apply to start again[.]", _refused(case, expected_request_id=stood))


@pytest.mark.parametrize("wrong", ["older version", "operator", "source"])
def test_another_commit_that_cannot_go_in_closes_nothing(monkeypatch, wrong):
    case, _, _ = _cut_off(monkeypatch)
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


#: The step that refuses, and after what the power goes. Only a refusal by the last step has a render to take away.
CUTS = {"closed file": ("render", updater, "_write", lambda *args: args[0].parent.name == "closed-updates"),
        "render": ("prepare", update_entry, "_retire_unconsented_render", lambda *args: True),
        "checkout": ("dependencies", updater, "_discard_candidate_checkout", lambda *args: True)}


@pytest.mark.parametrize("cut", CUTS)
def test_a_closing_that_was_cut_is_finished_by_the_next_call(monkeypatch, cut):
    case, before, _ = _cut_off(monkeypatch)
    step, owner, name, when = CUTS[cut]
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
            updater.apply_or_continue(case.installation)
    assert _view(case)["stopped"]["message"].endswith("was closed. Run host update continue to finish closing it.")
    finished = updater.apply_or_continue(case.installation)
    assert finished["dispatch"] == "closed" and finished["update"]["request_id"] == before["request_id"]
    assert finished["message"].endswith("was closed." + AGAIN)
    _closed(case, before)


def test_a_closing_that_fails_still_says_why_the_update_was_refused(monkeypatch):
    case, before, later = _cut_off(monkeypatch)

    def full(*_args):
        raise OSError("No space left on device")
    with monkeypatch.context() as patch:
        _fails(patch, "render")
        patch.setattr(updater, "_discard_candidate_checkout", full)
        assert _refused(case) == _words(later) + " Run host update continue to finish closing it."
    assert updater.apply_or_continue(case.installation)["dispatch"] == "closed"
    _closed(case, before)


def test_an_update_whose_replaced_record_was_not_kept_waits_as_before(monkeypatch):
    """Prepared by an updater from before this one."""
    case, _, later = _cut_off(monkeypatch)
    stood = read_update(case.installation)["request_id"]
    updater.replaced_record(UpdateStore(case.installation), stood).unlink()
    assert _refused(case, case.add_target("Another")) == "continue the existing frozen target before requesting another"
    _fails(monkeypatch, "render")
    assert _refused(case) == (f"The update stopped during render: {WHY}. Once that is put right, run host update "
                              "continue.")
    record = read_update(case.installation)
    assert (record["request_id"], record["target"], record["phase"]) == (stood, later, "prepare")


def test_a_unit_that_cannot_be_paused_closes_the_update_and_nothing_is_said_twice(monkeypatch):
    case, before, later = _cut_off(monkeypatch)
    timer = next(unit for unit, row in before["consumers"].items()
                 if unit.endswith(".timer") and not row["intent"]["declaration"]["bot"])
    case.native.states[timer] = "enabled loaded failed"
    assert _refused(case) == _words(later, (
        f"{timer} has failed and was given up. Look at why, and start it again with systemctl --user restart {timer}. "
        f"To leave it off instead, run systemctl --user reset-failed {timer}. "
        "The update then leaves it off too")) + AGAIN
    _closed(case, before)


def test_a_long_reason_leaves_room_for_the_way_on_and_no_key_is_kept(monkeypatch):
    case, _, _ = _cut_off(monkeypatch)
    _fails(monkeypatch, "render",
           said=f"{case.root}/fleet.yaml: MADE_UP_TOKEN=abcdefghijklmnop123 " + "too long " * 120)
    said = _refused(case)
    assert updater.error_line(updater.UpdateError(said)) == said
    assert said.endswith(" Nothing was stopped, and the update was closed." + AGAIN)
    kept = next((case.root / "state/closed-updates").iterdir()).read_text()
    for text in (said, kept):
        assert "abcdefghijklmnop123" not in text and str(case.root) not in text and "<data root>/fleet.yaml" in text


def test_a_team_file_the_check_refuses_stops_the_update_in_words_that_say_what_to_write(tmp_path, monkeypatch):
    """The words of a real render's refusal, recorded and told as a computer records and tells them (#4149)."""
    case = _in_use(tmp_path, monkeypatch)
    team = case.root / "local/web-app/fleet.yaml"
    document = yaml.safe_load(team.read_bytes())
    document["fleet"].setdefault("defaults", {}).setdefault("jobs", {})["weekly-worker-restart"] = {"enroll": "false"}
    team.write_text(yaml.safe_dump(document, sort_keys=False))
    before, config, states = read_update(case.installation), _config(case), dict(case.native.states)
    later, runs = case.add_target(), len(case.dispatches)
    in_process = updater._application_stage

    def as_its_own_process(store, stage, command, **_options):
        try:
            in_process(store, "render")
        except (updater.UpdateError, OSError, ValueError, RuntimeError) as exc:  # as update_entry prints one
            return subprocess.CompletedProcess(command, 6, "", f"update application stage: {exc}\n")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(updater, "_run_stage", as_its_own_process)
    monkeypatch.setattr(updater, "_application_environment", lambda *_: {})  # for a process that is not started
    monkeypatch.setattr(updater, "_application_stage", lambda store, name, **options:
                        (_RECORDING_STAGE if name == "render" else in_process)(store, name, **options))
    why = ("update application stage: invalid fleet configuration: <data root>/local/web-app/fleet.yaml: "
           "defaults.jobs.weekly-worker-restart.enroll must be true or false, got a text; write true or false without "
           "quotes, or leave the line out for the job's own default")
    assert _refused(case, later) == _words(later, why) + AGAIN
    _closed(case, before)
    assert _config(case) == config and case.native.states == states and len(case.dispatches) == runs
    assert why in _view(case)["closed"]["message"]
