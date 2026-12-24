"""A file changed after an update was prepared and before it touched anything.

Such an update could only be finished by undoing the change. It can now also be closed, so that the
change goes in. An addition and an ordinary update share the check, the words and the closing.
"""

from __future__ import annotations

import json

import pytest

from claudlobby import git_update as updater, update_entry, update_operation, update_services
from claudlobby.git_update import UpdateStore, read_update
from claudlobby.planned_restart import marker_path, write_marker
from claudlobby.team_add import TeamAddRefused
from tests.prepared_computer import put_back, saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import BOTS, _add, _add_bot, _bots, _config, _in_use

CHANGED = "<data root>/local/web-app/fleet.yaml changed after "
STARTED = (CHANGED + "you started this. No bot was stopped. To take the change in, run host update continue to clear this "
           "start, then plan it again. To go on without the change, undo it, then run host update continue.")
UPDATE = (CHANGED + "this update started. No bot was stopped. To take the change in, run host update apply again. To go on "
          "without it, undo the change, then run host update continue.")
KINDS = ["update", "team", "bot"]


@pytest.fixture(autouse=True)
def _sessions(monkeypatch):
    """The test computer has no tmux, so every session reads as gone. While the updater looks at the files, a bot
    is up when its unit is. (`mark_session_gone`'s own tests cover the proof.)"""
    look = update_operation.note_changed_input

    def looking(store, adapter):
        with monkeypatch.context() as patch:
            patch.setattr(update_services, "session_gone",
                          lambda row, key, native: not native.states[key].endswith(" active"))
            return look(store, adapter)
    monkeypatch.setattr(update_operation, "note_changed_input", looking)


def _file(case):
    return case.root / "local/web-app/fleet.yaml"


def _change(case, note=b"# a note\n"):
    _file(case).write_bytes(_file(case).read_bytes() + note)


def _job(case):
    """One run of the job, with the outcome its own entry would save."""
    failure = None
    try:
        case.run_job()
    except Exception as exc:
        failure = exc
        with UpdateStore(case.installation) as store:
            record = store.load()
            record["job_dispatch"]["state"] = "entered"
            store.save(record)
            updater._record_outcome(store, returned=False, entered=True, proven=True, failure=exc)
    return failure


def _stopped(tmp_path, monkeypatch, kind):
    """An update that was dispatched and refused by its job, because a file changed first; put back from a copy."""
    case = put_back(f"stopped {kind}", lambda _folder, patch: _stopping(patch, kind), monkeypatch)
    return case, *case.stopped


def _stopping(monkeypatch, kind):
    case = _in_use(None, monkeypatch)
    before = read_update(case.installation)
    if kind == "update":
        case.later = case.add_target()
        updater.apply_or_continue(case.installation, target=case.later)
    else:
        _add(case, kind)
    unchanged = _file(case).read_bytes()
    _change(case)
    assert str(_job(case)) == (UPDATE if kind == "update" else STARTED)
    case.stopped = [before, unchanged]
    return case


def _view(case):
    return updater._status(case.installation, "status")


def _running(case):
    return all(case.native.states[f"com.claudlobby.{fleet}.{bot}.service"].endswith(" active")
               for fleet, bot in _bots(case))


def _closed(case, before):
    """The last finished update stands again, and nothing of the closed one is left in its way."""
    record, state = read_update(case.installation), case.root / "state"
    assert (record["request_id"], record["phase"]) == (before["request_id"], "done")
    assert not (state / "update-work/render").exists() and not list((state / "update-work").glob("candidate-*"))
    assert not list(state.glob("update-before-*")) and not (case.root / "local/docs-site").exists()
    view = _view(case)  # the older record's render is gone, so there is nothing to compare its switches with
    assert "stopped" not in view and "switches" not in view and _running(case)


@pytest.mark.parametrize("kind", KINDS)
def test_status_says_which_file_changed_and_both_ways_out(tmp_path, monkeypatch, kind):
    case, _, _ = _stopped(tmp_path, monkeypatch, kind)
    said, way = (UPDATE, "apply") if kind == "update" else (STARTED, "continue")
    assert _view(case)["stopped"] == {"message": said, "next": f"claudlobby host update {way}"}
    assert _running(case)
    # Adding something else meanwhile is told the same.
    if kind != "bot":
        with pytest.raises(TeamAddRefused) as caught:
            _add_bot(case)
        assert caught.value.code == "busy" and str(caught.value) == said


@pytest.mark.parametrize("kind", KINDS)
def test_undoing_the_change_and_continuing_finishes_what_was_started(tmp_path, monkeypatch, kind):
    case, _, unchanged = _stopped(tmp_path, monkeypatch, kind)
    request_id = read_update(case.installation)["request_id"]
    _file(case).write_bytes(unchanged)
    assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
    done = case.run_job()
    assert (done["request_id"], done["phase"], done["health_errors"]) == (request_id, "done", {})
    assert len(_bots(case)) == BOTS.get(kind, 3) and _running(case)
    assert not list((case.root / "state").glob("update-before-*"))


def test_continue_refuses_an_ordinary_update_before_it_dispatches(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    stood, runs = read_update(case.installation)["request_id"], len(case.dispatches)
    for expected in (None, stood):
        with pytest.raises(updater.UpdateError) as caught:
            updater.apply_or_continue(case.installation, expected_request_id=expected)
        assert str(caught.value) == UPDATE
    assert read_update(case.installation)["request_id"] == stood and len(case.dispatches) == runs


@pytest.mark.parametrize("version", ["same", "newer", "none", "no-tested-branch"])
def test_apply_closes_the_stopped_update_and_starts_again_from_the_changed_file(tmp_path, monkeypatch, capsys, version):
    """`no-tested-branch`: without a commit, from Claudlobby's own source before its branch `tested` exists. A newer
    version is there. The installed one stays all the same, and the change goes in."""
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    stood = read_update(case.installation)["request_id"]
    target = {"same": case.later}.get(version)
    if version == "newer":
        target = case.add_target("Later still")
    found, installed = case.later, updater._head(case.installation)
    if version == "no-tested-branch":
        found = installed
        monkeypatch.setattr(updater, "_fetch_prepared_target", lambda installation, asked: updater._newest_tested(
            installation, installed, "refs/heads/main", case.later, None))
    else:
        monkeypatch.setattr(updater, "_fetch_prepared_target", lambda installation, asked: asked or found)
    assert updater.apply_or_continue(case.installation, target=target,
                                     from_prepared_remote=True)["job"] == {"dispatch": "started"}
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {} and done["request_id"] != stood
    assert done["target"] == (target or found) and _running(case)
    said = capsys.readouterr().err
    assert (f"The stopped update to {case.later} is closed." in said) is (done["target"] != case.later)
    assert (f"could not be read from the source. This update keeps your version, {installed}, and takes in edited "
            "settings." in said) is (version == "no-tested-branch")
    assert _config(case)["fleets"]["web-app"]["fleet"].endswith("# a note\n")
    # The closed one still answers for itself.
    with pytest.raises(updater.UpdateError, match=f"^Update {stood} was closed at .*: {CHANGED}this update started. "
                                                  "No bot was stopped, and the update was closed. "
                                                  "Run host update apply to start again.$"):
        updater.apply_or_continue(case.installation, expected_request_id=stood)


def test_a_version_that_cannot_be_had_closes_nothing(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    stood = read_update(case.installation)["request_id"]

    def away(*_args):
        raise updater.UpdateError("the source is away")
    monkeypatch.setattr(updater, "_fetch_prepared_target", away)
    with pytest.raises(updater.UpdateError, match="the source is away"):
        updater.apply_or_continue(case.installation, from_prepared_remote=True)
    assert read_update(case.installation)["request_id"] == stood
    assert not (case.root / "state/closed-updates").exists()


@pytest.mark.parametrize("kind", ["team", "bot"])
def test_continue_clears_an_addition_and_it_can_be_planned_again(tmp_path, monkeypatch, kind):
    case, before, _ = _stopped(tmp_path, monkeypatch, kind)
    stood = read_update(case.installation)["request_id"]
    with pytest.raises(updater.UpdateError) as caught:  # apply has nothing to start again
        updater.apply_or_continue(case.installation, target=case.target, from_prepared_remote=True)
    assert str(caught.value) == STARTED
    said = updater.apply_or_continue(case.installation)
    assert (said["dispatch"], said["message"]) == (
        "closed", CHANGED + "you started this. No bot was stopped, and the start was cleared. Plan it again.")
    assert said["update"]["request_id"] == before["request_id"]
    _closed(case, before)
    with pytest.raises(updater.UpdateError, match=f"^Update {stood} was closed at "):
        updater.apply_or_continue(case.installation, expected_request_id=stood)
    # The change goes in by its own update, and then the addition does.
    assert case.update(case.add_target())["phase"] == "done"
    case.target = updater._head(case.installation)
    _add(case, kind)
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == BOTS[kind] and _running(case)


def test_a_new_teams_own_file_changed_after_its_start_is_kept_aside(tmp_path, monkeypatch, capsys):
    case = _in_use(tmp_path, monkeypatch)
    before = read_update(case.installation)
    _add(case, "team")
    path = case.root / "local/docs-site/fleet.yaml"
    path.write_bytes(path.read_bytes() + b"# mine\n")
    request_id = read_update(case.installation)["request_id"]
    assert "local/docs-site/fleet.yaml changed after you started this." in str(_job(case))
    assert updater.apply_or_continue(case.installation)["dispatch"] == "closed"
    aside = updater.set_aside_path(path, request_id)
    assert aside.read_bytes().endswith(b"# mine\n") and not path.exists()
    assert str(aside) in capsys.readouterr().err
    assert read_update(case.installation)["request_id"] == before["request_id"]


@pytest.mark.parametrize("kind", KINDS)
def test_one_stop_on_record_and_everything_goes_on_as_it_did(tmp_path, monkeypatch, kind):
    """A stop, even of one timer only, means that the update must finish."""
    case, _, _ = _stopped(tmp_path, monkeypatch, kind)
    with UpdateStore(case.installation) as store:
        record = store.load()
        record["consumers"][next(key for key in sorted(record["consumers"]) if key.endswith(".timer"))]["stop"] = "started"
        store.save(record)
    assert updater.changed_words(record) is None
    with pytest.raises(updater.UpdateError, match="continue the existing frozen target before requesting another"):
        updater.apply_or_continue(case.installation, target=case.add_target("Later still"))
    request_id = record["request_id"]
    assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
    assert read_update(case.installation)["request_id"] == request_id
    assert not (case.root / "state/closed-updates").exists()


@pytest.mark.parametrize("kind", KINDS)
def test_a_job_that_still_runs_is_only_attached_to(tmp_path, monkeypatch, kind):
    case, _, _ = _stopped(tmp_path, monkeypatch, kind)
    request_id, case.job_state = read_update(case.installation)["request_id"], "running"
    assert updater.apply_or_continue(case.installation)["job"]["dispatch"] == "attached"
    assert read_update(case.installation)["request_id"] == request_id


def test_a_second_change_between_closing_and_starting_goes_in_too(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    close = updater.close_untouched_update

    def closing(store):
        record = close(store)
        _change(case, b"# another\n")
        return record
    monkeypatch.setattr(updater, "close_untouched_update", closing)
    updater.apply_or_continue(case.installation, target=case.later)
    assert case.run_job()["phase"] == "done"
    assert _config(case)["fleets"]["web-app"]["fleet"].endswith("# a note\n# another\n")


def test_a_second_change_after_starting_again_stops_that_update_the_same_way(tmp_path, monkeypatch):
    case, before, _ = _stopped(tmp_path, monkeypatch, "update")
    updater.apply_or_continue(case.installation, target=case.later)
    _change(case, b"# another\n")
    assert str(_job(case)) == UPDATE
    updater.apply_or_continue(case.installation, target=case.later)
    assert case.run_job()["phase"] == "done" and len(list((case.root / "state/closed-updates").iterdir())) == 2


class _Cut(BaseException):
    """The power goes: nothing after this line runs."""


CUTS = {"closed file": (updater, "_write", lambda *args: args[0].parent.name == "closed-updates"),
        "marks": (update_operation, "clear_restarting_marks", lambda *args: True),
        "render": (update_entry, "_retire_closed_update", lambda *args: True),
        "checkout": (updater, "_discard_candidate_checkout", lambda *args: True),
        "team file": (updater, "_clear_team_files", lambda *args: True),
        "record": (updater, "_put_back_replaced", lambda *args: True)}


@pytest.mark.parametrize("undone", [False, True], ids=["still changed", "put back"])
@pytest.mark.parametrize("cut", CUTS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_closing_cut_after_any_step_is_finished_whatever_the_files_say(tmp_path, monkeypatch, kind, cut, undone):
    case, before, unchanged = _stopped(tmp_path, monkeypatch, kind)
    request_id = read_update(case.installation)["request_id"]
    owner, name, when = CUTS[cut]
    real = getattr(owner, name)

    def dying(*args, **kwargs):
        result = real(*args, **kwargs)
        if when(*args):
            raise _Cut(name)
        return result
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, dying)
        with pytest.raises(_Cut):
            updater.apply_or_continue(case.installation, target=case.later if kind == "update" else None)
    if undone:
        _file(case).write_bytes(unchanged)
    runs = len(case.dispatches)
    if cut == "record":
        assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    else:
        # Until it is finished, status says that it was closed, and nothing can be added.
        view = _view(case)
        said = view["stopped"]
        assert "switches" not in view  # it publishes none any more, and its render may be gone in part
        assert said["message"].endswith("was closed. Run host update continue to finish closing it." if kind == "update"
                                        else "was cleared. Run host update continue to finish closing it.")
        assert said["next"] == "claudlobby host update continue"
        with pytest.raises(TeamAddRefused) as caught:
            _add_bot(case)
        assert caught.value.code == "busy"
        finished = updater.apply_or_continue(case.installation)
        assert finished["dispatch"] == "closed" and finished["update"]["request_id"] == before["request_id"]
    assert len(case.dispatches) == runs
    _closed(case, before)
    with pytest.raises(updater.UpdateError, match=f"^Update {request_id} was closed at "):
        updater.apply_or_continue(case.installation, expected_request_id=request_id)
    # Then the ordinary way on is open.
    assert case.update(case.add_target("Later still"))["phase"] == "done" and _running(case)


@pytest.mark.parametrize("cut", ["closed file", "render"])
def test_apply_finishes_a_cut_closing_and_then_starts(tmp_path, monkeypatch, cut):
    case, _, unchanged = _stopped(tmp_path, monkeypatch, "update")
    owner, name, when = CUTS[cut]
    real = getattr(owner, name)

    def dying(*args, **kwargs):
        result = real(*args, **kwargs)
        if when(*args):
            raise _Cut(name)
        return result
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, dying)
        with pytest.raises(_Cut):
            updater.apply_or_continue(case.installation, target=case.later)
    _file(case).write_bytes(unchanged)
    assert updater.apply_or_continue(case.installation, target=case.later)["job"] == {"dispatch": "started"}
    assert case.run_job()["phase"] == "done" and _running(case)


def test_a_cut_between_putting_the_old_record_back_and_saving_the_new_one_loses_nothing(tmp_path, monkeypatch):
    case, before, _ = _stopped(tmp_path, monkeypatch, "update")

    def cut(*_args, **_kwargs):
        raise _Cut()
    with monkeypatch.context() as patch:
        patch.setattr(updater.UpdateStore, "prepare_target", cut)
        with pytest.raises(_Cut):
            updater.apply_or_continue(case.installation, target=case.later)
    assert read_update(case.installation)["request_id"] == before["request_id"]
    assert _view(case).get("stopped") is None
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"
    updater.apply_or_continue(case.installation, target=case.later)
    assert case.run_job()["phase"] == "done"


def test_closing_takes_its_own_restart_marks_off_and_no_other(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    record = read_update(case.installation)
    mine, other = update_operation._restarting(record)[:2]
    write_marker(mine, request_id=record["request_id"], reason="update")
    write_marker(other, request_id="another", reason="update")
    updater.apply_or_continue(case.installation, target=case.later)
    assert not marker_path(mine).exists() and marker_path(other).exists()


def test_the_closed_updates_file_names_the_file_and_never_a_value(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    updater.apply_or_continue(case.installation, target=case.add_target())
    _change(case, b"# made-up-value\n")
    failure = str(_job(case))
    if CHANGED not in failure:
        pytest.fail(failure)
    updater.apply_or_continue(case.installation, target=updater.read_update(case.installation)["target"])
    kept = next((case.root / "state/closed-updates").iterdir())
    assert "made-up-value" not in kept.read_text() + failure
    assert json.loads(kept.read_text())["file"] == "<data root>/local/web-app/fleet.yaml" and kept.stat().st_mode & 0o77 == 0


def test_an_update_whose_replaced_record_was_not_kept_can_only_go_on_without_the_change(tmp_path, monkeypatch):
    """Prepared by an updater from before this one."""
    case, _, unchanged = _stopped(tmp_path, monkeypatch, "update")
    updater.replaced_record(UpdateStore(case.installation), read_update(case.installation)["request_id"]).unlink()
    said = (CHANGED + "this update started. No bot was stopped. To go on, undo the change, then run host update continue.")
    for target in (None, case.later):
        with pytest.raises(updater.UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=target)
        assert str(caught.value) == said
    assert _view(case)["stopped"] == {"message": said, "next": "claudlobby host update continue"}
    _file(case).write_bytes(unchanged)
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done"


def test_a_job_started_while_a_closing_is_unfinished_does_nothing_and_tells_nobody(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    told = []
    for name in ("_notify_unfinished", "_record_stopped_run"):
        monkeypatch.setattr(updater, name, lambda *args, name=name: told.append(name))

    def cut(*_args):
        raise _Cut()
    with monkeypatch.context() as patch:
        patch.setattr(updater, "_discard_candidate_checkout", cut)
        with pytest.raises(_Cut):
            updater.apply_or_continue(case.installation, target=case.later)
    stood = (case.root / "state/update.json").read_bytes()
    updater._run_native_update(case.installation)
    assert not told and (case.root / "state/update.json").read_bytes() == stood
    updater.apply_or_continue(case.installation, target=case.later)
    assert not told and case.run_job()["phase"] == "done"


def test_a_version_that_does_not_follow_from_this_one_closes_nothing(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    stood = read_update(case.installation)["request_id"]
    older = updater._git(case.installation, "rev-parse", "HEAD~1").stdout.decode().strip()
    with pytest.raises(updater.UpdateError, match="not a fast-forward"):
        updater.apply_or_continue(case.installation, target=older)
    assert read_update(case.installation)["request_id"] == stood
    assert not (case.root / "state/closed-updates").exists()


def test_a_refused_operator_closes_nothing(tmp_path, monkeypatch):
    case, _, _ = _stopped(tmp_path, monkeypatch, "update")
    stood = read_update(case.installation)["request_id"]

    def refused(store, **_options):
        raise updater.UpdateError("run it from your own shell")
    monkeypatch.setattr(updater, "_authorize_operator", refused)
    with pytest.raises(updater.UpdateError, match="from your own shell"):
        updater.apply_or_continue(case.installation, target=case.later)
    assert read_update(case.installation)["request_id"] == stood


@pytest.mark.parametrize("kind", KINDS)
def test_a_bot_that_went_down_meanwhile_is_brought_back_by_this_update_only(tmp_path, monkeypatch, kind):
    """No bot can start while the update waits, and a new update would take this one as stopped."""
    case, _, unchanged = _stopped(tmp_path, monkeypatch, kind)
    request_id, unit = read_update(case.installation)["request_id"], "com.claudlobby.web-app.engineer.service"
    up = case.native.states[unit]
    case.native.states[unit] = up.replace(" active", " inactive")
    said = " No bot was stopped. engineer went down since, and only this update starts it again. " \
           "Undo the change, then run host update continue."
    for target in (None, case.later if kind == "update" else case.target):
        with pytest.raises(updater.UpdateError) as caught:
            updater.apply_or_continue(case.installation, target=target)
        assert str(caught.value).endswith(said)
    assert read_update(case.installation)["request_id"] == request_id
    assert not (case.root / "state/closed-updates").exists()
    assert _view(case)["stopped"]["next"] == "claudlobby host update continue"
    case.native.states[unit] = up
    _file(case).write_bytes(unchanged)
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done" and _running(case)


@pytest.mark.parametrize("kind", KINDS)
def test_the_alert_gives_the_same_ways_on(tmp_path, monkeypatch, kind):
    case, _, _ = _stopped(tmp_path, monkeypatch, kind)
    record = read_update(case.installation)
    text = updater._unfinished_text(case.root, record, updater.UpdateError("application stage quiesce refused"))
    assert text.endswith(f"phase quiesce): {UPDATE if kind == 'update' else STARTED}")


def test_a_bot_stopped_by_a_person_meanwhile_does_not_count_as_touched(tmp_path, monkeypatch):
    from pathlib import Path

    from claudlobby.stop_record import read_stop, write_stop
    case, before, _ = _stopped(tmp_path, monkeypatch, "bot")
    folder = next(Path(unit["working_directory"]) for unit in _config(case)["units"]
                  if unit["scope"] == "bot" and unit["bot"] == "engineer")
    write_stop(folder, by="operator", reason=None, request_id="one")
    unit = "com.claudlobby.web-app.engineer.service"
    case.native.states[unit] = case.native.states[unit].replace(" active", " inactive")
    assert updater.apply_or_continue(case.installation)["dispatch"] == "closed"
    assert read_update(case.installation)["request_id"] == before["request_id"] and read_stop(folder) is not None


def test_closing_the_first_reviewed_update_keeps_enrollment(tmp_path, monkeypatch):
    from tests.test_update_promotion import _enrolled_team, _review

    case, directory = _enrolled_team(tmp_path, monkeypatch)
    target = case.add_target()
    with pytest.raises(updater.UpdateError, match="canary approval"):
        updater.apply_or_continue(case.installation, target=target)
    first = read_update(case.installation)
    _review(directory, first)
    assert updater.apply_or_continue(case.installation)["job"] == {"dispatch": "started"}
    _change(case)
    assert str(_job(case)) == UPDATE
    directory.rename(directory.with_name("aside"))
    runs = list(case.dispatches)
    with pytest.raises(updater.UpdateError, match="canary approval"):
        updater.apply_or_continue(case.installation, target=target)
    replacement = read_update(case.installation)
    assert replacement["request_id"] != first["request_id"] and replacement["promotion"] is None
    assert replacement["awaiting_review"] != first["awaiting_review"]
    assert case.dispatches == runs and _running(case)
