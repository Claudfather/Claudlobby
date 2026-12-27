"""Adding a second team, or a bot to a running team, on a computer already in use.

The computer is tests/no_team_start.py's, with its first team added and running. An addition is the
one route that may bring new names; everything here also proves what an ordinary update still refuses.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
import yaml

from claudlobby import activation_identity, bot_add, git_update as updater
from claudlobby.active_config import read_current_config
from claudlobby.git_update import read_update
from tests.prepared_computer import put_back, saved_copies_unchanged  # noqa: F401
from tests.test_update_addition import _computer, _start, _team

DESIGNER = {"name": "designer", "expertise": ["local-project"], "model": "sonnet",
            "mission": "Draw the page before it is built."}


def _config(case):
    return read_current_config(case.root, installation=case.installation)


def _in_use(tmp_path, monkeypatch):
    """A computer whose first team, web-app, is running, put back from a copy. It is not in `tmp_path`."""
    return put_back("in use", _first_team_started, monkeypatch)


def _first_team_started(folder, monkeypatch):
    case = _computer(folder, monkeypatch)
    _start(case)
    assert case.run_job()["phase"] == "done"
    assert set(_config(case)["fleets"]) == {"web-app"}
    return case


def _second(case, name="docs-site", **changes):
    """A second team's file: {path: bytes}."""
    body = yaml.safe_load(next(iter(_team(case).values())))
    body["fleet"].update({"name": name, "service_prefix": f"com.claudlobby.{name}", **changes})
    return {str(case.root / f"local/{name}/fleet.yaml"): yaml.safe_dump(body, sort_keys=False).encode()}


def _authored(case):
    """Every team file, and anything an addition left beside one (hidden or set aside), by its bytes."""
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted((case.root / "local").glob("*/*")) if path.is_file()}


def _registered(case):
    from claudlobby.plane.db import connect_ro, db_file
    connection = connect_ro(db_file(case.root))
    try:
        return sorted(row[0] for row in connection.execute(
            "SELECT alias FROM identity_registry WHERE kind IN ('fleet', 'bot_instance')"))
    finally:
        connection.close()


def _state(case):
    """What a refused addition must leave exactly as it was, but for the update record it cleared."""
    return _config(case), _authored(case), _registered(case), dict(case.native.states), len(case.dispatches)


def _bots(case):
    return {(unit["fleet"], unit["bot"]) for unit in _config(case)["units"]
            if unit["scope"] == "bot" and unit["platform"] == "Linux"}


def _add_bot(case, bot=DESIGNER, fleet="web-app"):
    package, content = case.package(case.target), yaml.safe_dump(bot).encode()
    plan = bot_add.plan_bot(package, fleet, content)
    return bot_add.start_bot(package, fleet, content, plan["review"])


#: How many bots run after each addition. ``first`` is the first team on an empty computer, by the same road.
BOTS = {"first": 3, "team": 6, "bot": 4}


def _ready(tmp_path, monkeypatch, which):
    return _computer(tmp_path, monkeypatch) if which == "first" else _in_use(tmp_path, monkeypatch)


def _add(case, which):
    if which == "bot":
        _add_bot(case)
    else:
        _start(case, None if which == "first" else _second(case))


# What each finishes with.

def test_a_second_team_is_added_beside_the_first(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _config(case)
    files = _second(case)
    _start(case, files)
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    after = _config(case)
    assert set(after["fleets"]) == {"web-app", "docs-site"}
    # The first team keeps its declaration and its identities, and its bots are running again.
    assert after["fleets"]["web-app"] == before["fleets"]["web-app"]
    assert after["identities"]["fleets"]["web-app"] == before["identities"]["fleets"]["web-app"]
    assert {name: Path(name).read_bytes() for name in files} == files
    for fleet in ("web-app", "docs-site"):
        for bot in ("lead", "engineer", "reviewer"):
            assert case.native.states[f"com.claudlobby.{fleet}.{bot}.service"].endswith(" active")
    # An ordinary update still goes through with both teams.
    later = case.update(case.add_target())
    assert later["phase"] == "done" and set(_config(case)["fleets"]) == {"web-app", "docs-site"}


def test_a_bot_is_added_to_a_running_team(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before, authored = _config(case), _authored(case)
    plan = _add_bot(case)
    # The person was told which bots restart, and the team's file waits for publication.
    assert set(plan["restart"]) == {"web-app/lead", "web-app/engineer", "web-app/reviewer"}
    assert _authored(case) == authored
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    after = _config(case)
    assert _bots(case) == {("web-app", bot) for bot in ("lead", "engineer", "reviewer", "designer")}
    old, new = (item["identities"]["fleets"]["web-app"] for item in (before, after))
    assert {**new, "bots": {name: uid for name, uid in new["bots"].items() if name != "designer"}} == old
    team = yaml.safe_load((case.root / "local/web-app/fleet.yaml").read_bytes())["fleet"]
    # The lead can hand it work.
    assert "designer" in team["bots"]["lead"]["manages"]
    assert "designer" in team["teams"]["project"]["workers"]
    assert case.native.states["com.claudlobby.web-app.designer.service"].endswith(" active")
    # The next update archives this record and goes through.
    assert case.update(case.add_target())["phase"] == "done" and len(_bots(case)) == 4


# A refused one changes nothing.

@pytest.mark.parametrize("wrong", ["name", "prefix", "manager", "file"])
def test_a_refused_team_changes_nothing(tmp_path, monkeypatch, wrong):
    case = _in_use(tmp_path, monkeypatch)
    said = {"name": "requested fleet|must be unique", "prefix": "must be unique",
            "manager": "is not in fleet.bots", "file": "already exists"}[wrong]
    files = {"name": lambda: {str(case.root / "local/other/fleet.yaml"): next(iter(_team(case).values()))},
             "prefix": lambda: _second(case, service_prefix="com.claudlobby.web-app"),
             "manager": lambda: _second(case, manager="nobody"),
             "file": lambda: {str(case.root / "local/web-app/fleet.yaml"): b"fleet: {name: mine}\n"}}[wrong]()
    before = _state(case)
    with pytest.raises((updater.UpdateError, ValueError), match=said):
        _start(case, files)
    assert _state(case) == before
    assert not updater.unfinalized_addition(read_update(case.installation) or {"phase": "done"})
    assert case.update(case.add_target())["phase"] == "done"


@pytest.mark.parametrize("which", BOTS)
def test_one_refused_late_in_preparation_changes_nothing(tmp_path, monkeypatch, which):
    """The last checks run after the updater has written its plan down. A refusal there is still a refusal:
    no later update or `continue` may bring back what the person was told did not happen."""
    from claudlobby import update_operation
    case = _ready(tmp_path, monkeypatch, which)
    before, bots = _state(case), len(_bots(case))

    def refused(*_args):
        raise updater.UpdateError("no room to keep the earlier files")
    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "prepare_publication", refused)
        with pytest.raises((updater.UpdateError, ValueError), match="no room"):
            _add(case, which)
    # First what matters most: a plain `continue` has nothing to start.
    assert updater.apply_or_continue(case.installation).get("dispatch") == "nothing_pending"
    assert _state(case) == before
    assert "closed" not in updater._status(case.installation, "status")  # that is the word for an ordinary update
    assert case.update(case.add_target())["phase"] == "done" and len(_bots(case)) == bots


def test_an_addition_carries_no_other_edit(tmp_path, monkeypatch):
    """A hand edit to the first team waits for its own update; it never rides along on a new team."""
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app/fleet.yaml"
    path.write_bytes(path.read_bytes().replace(b"model: opus", b"model: sonnet"))
    before = _state(case)
    with pytest.raises(updater.UpdateError, match="The team web-app changed and isn't live yet"):
        _start(case, _second(case))
    assert _state(case) == before


@pytest.mark.parametrize("which", BOTS)
def test_a_failed_registration_is_finished_by_continue(tmp_path, monkeypatch, which):
    """Names are registered at publication, with every bot stopped: a failure there must have a way on."""
    case = _ready(tmp_path, monkeypatch, which)
    _add(case, which)
    request_id = read_update(case.installation)["request_id"]

    def refused(context):
        raise activation_identity.ActivationError("the database is away")
    with monkeypatch.context() as patch:
        patch.setattr(activation_identity, "_registry_scan", refused)
        with pytest.raises(Exception, match="the database is away"):
            case.run_job()
    updater.apply_or_continue(case.installation, expected_request_id=request_id)
    done = case.run_job()
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert len(_bots(case)) == BOTS[which]
    assert all(case.native.states[f"com.claudlobby.{fleet}.{bot}.service"].endswith(" active")
               for fleet, bot in _bots(case))


@pytest.mark.parametrize("which", ["team", "bot"])
def test_a_registration_that_changes_what_was_here_is_never_published(tmp_path, monkeypatch, which):
    from copy import deepcopy
    from claudlobby import update_operation
    case = _in_use(tmp_path, monkeypatch)
    before, real = _config(case), update_operation.read_registry_identity_bindings
    _add(case, which)

    def changed(*args, **kwargs):
        identities = deepcopy(real(*args, **kwargs))
        identities["fleets"]["web-app"]["fleet_uid"] = "another"
        return identities
    with monkeypatch.context() as patch:
        patch.setattr(update_operation, "read_registry_identity_bindings", changed)
        with pytest.raises(updater.UpdateError, match="changed identities this computer already had"):
            case.run_job()
    assert _config(case) == before
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == BOTS[which]


@pytest.mark.parametrize("which", ["team", "bot"])
def test_an_edit_after_the_start_stops_the_job_before_any_bot(tmp_path, monkeypatch, which):
    """Undoing the edit and continuing is the way on, as for any update."""
    case = _in_use(tmp_path, monkeypatch)
    before = _config(case)
    _add(case, which)
    path = case.root / "local/web-app/fleet.yaml"
    content = path.read_bytes()
    path.write_bytes(content + b"# a note\n")
    with pytest.raises(updater.UpdateError, match=r"fleet\.yaml changed after you started this\. No bot was stopped"):
        case.run_job()
    assert _config(case) == before
    assert all(case.native.states[f"com.claudlobby.web-app.{bot}.service"].endswith(" active")
               for bot in ("lead", "engineer", "reviewer"))
    path.write_bytes(content)
    updater.apply_or_continue(case.installation)
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == BOTS[which]


class _Killed(BaseException):
    """The job's process ends here: nothing after this line runs, and nothing is recorded about it."""


def _after(patch, owner, name, *, when=lambda *args: True):
    """Kill the job as soon as `owner.name` has done its work, the first time `when` accepts its arguments."""
    real = getattr(owner, name)

    def dying(*args, **kwargs):
        result = real(*args, **kwargs)
        if when(*args):
            raise _Killed(name)
        return result
    patch.setattr(owner, name, dying)


def _stage(name):
    return lambda patch, case: _after(patch, updater, "_application_stage", when=lambda store, stage: stage == name)


def _native(functions, unit):
    """Kill it in the middle of a stage, just after one bot's unit was stopped or started."""
    return lambda patch, case: _after(patch, case.native, "call",
                                      when=lambda called, *args: called in functions and unit in args)


def _publication(patch, case):
    from claudlobby import update_operation
    _after(patch, update_operation, "apply_publication")


KILLS = {
    "one bot stopped": _native({"svc_activation_pause"}, "com.claudlobby.web-app.engineer.service"),
    "every bot stopped": _stage("quiesce"),
    "quiet": _stage("quiet"),
    "git": lambda patch, case: _after(patch, updater.UpdateStore, "cutover_git"),
    "environment": lambda patch, case: _after(patch, updater.UpdateStore, "cutover_environment"),
    "files published": _publication,
    "configuration committed": _stage("publish"),
    "one bot started": _native({"svc_activation_start", "svc_activation_resume"},  # a new bot, or one that ran before
                               "com.claudlobby.web-app.engineer.service"),
    "restored": _stage("restore"),
}


# An empty computer has no bot to stop.
@pytest.mark.parametrize("which,killed", [(which, killed) for which in BOTS for killed in KILLS
                                          if (which, killed) != ("first", "one bot stopped")])
def test_a_job_killed_at_any_step_is_finished_by_continue(tmp_path, monkeypatch, which, killed):
    """The updater's job can end part way with every bot down, and say nothing. `continue` goes on from there."""
    case = _ready(tmp_path, monkeypatch, which)
    before = None if which == "first" else _config(case)["identities"]["fleets"]["web-app"]
    _add(case, which)
    request_id = read_update(case.installation)["request_id"]
    with monkeypatch.context() as patch:
        KILLS[killed](patch, case)
        with pytest.raises(_Killed):
            case.run_job()
    updater.apply_or_continue(case.installation, expected_request_id=request_id)
    if read_update(case.installation)["phase"] != "done":
        case.run_job()
    done = read_update(case.installation)
    assert (done["request_id"], done["phase"], done["health_errors"]) == (request_id, "done", {})
    # Exactly the approved names, once each, and everybody is running.
    assert len(_bots(case)) == BOTS[which]
    assert all(case.native.states[f"com.claudlobby.{fleet}.{bot}.service"].endswith(" active")
               for fleet, bot in _bots(case))
    if before is not None:
        after = _config(case)["identities"]["fleets"]["web-app"]
        assert (after["fleet_uid"], after["manager_uid"]) == (before["fleet_uid"], before["manager_uid"])
        assert before["bots"].items() <= after["bots"].items()
    assert case.update(case.add_target())["phase"] == "done"


# What an ordinary update still refuses. These pass today.

def test_an_ordinary_update_still_refuses_a_team_nobody_added(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _config(case)
    path, content = next(iter(_second(case).items()))
    Path(path).parent.mkdir()
    Path(path).write_bytes(content)
    with pytest.raises(Exception, match="omits local fleet declarations"):
        updater.apply_or_continue(case.installation, target=case.add_target())
    assert _config(case) == before and all(
        case.native.states[f"com.claudlobby.web-app.{bot}.service"].endswith(" active")
        for bot in ("lead", "engineer", "reviewer"))


def test_an_ordinary_update_still_refuses_a_bot_nobody_added(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _config(case)
    path = case.root / "local/web-app/fleet.yaml"
    document = yaml.safe_load(path.read_bytes())
    document["fleet"]["bots"]["designer"] = {key: value for key, value in DESIGNER.items() if key != "name"}
    document["fleet"]["bots"]["designer"]["reports_to"] = "lead"
    document["fleet"]["bots"]["lead"]["manages"].append("designer")
    document["fleet"]["teams"]["project"]["workers"].append("designer")
    path.write_bytes(yaml.safe_dump(document, sort_keys=False).encode())
    with pytest.raises(Exception, match="existing Plane registry identity bindings are unavailable"):
        updater.apply_or_continue(case.installation, target=case.add_target())
    assert _config(case) == before
    # Registered by hand, it is still not an ordinary update's to add.
    from claudlobby.active_config import context_from_plan
    from claudlobby.config_plan import read_rendered
    record = read_update(case.installation)
    plan = read_rendered(case.root, record["candidate_render"])
    activation_identity._registry_scan(context_from_plan(plan, "web-app", package=case.package(record["target"])))
    with pytest.raises(Exception, match="identity changes require an explicit configuration scope"):
        updater.apply_or_continue(case.installation)
    assert _config(case) == before and os.path.exists(path)


@pytest.mark.parametrize("bot", ["engineer", "lead"])
def test_a_bot_stopped_after_the_update_looked_stays_down_and_the_update_goes_on(tmp_path, monkeypatch, bot):
    """The update notes which bots run, then prepares for minutes, and nothing holds a stop back meanwhile."""
    from claudlobby.stop_record import read_stop, write_stop
    case = _in_use(tmp_path, monkeypatch)
    _start(case, _second(case))
    folder = next(Path(unit["working_directory"]) for unit in _config(case)["units"]
                  if unit["scope"] == "bot" and unit["bot"] == bot)
    # What `bot stop` leaves, with --now or without.
    unit = f"com.claudlobby.web-app.{bot}.service"
    (case.directory / unit).unlink()
    case.native.states[unit] = "not-found not-found inactive"
    write_stop(folder, by="operator", reason=None, request_id="one")
    assert case.run_job()["phase"] == "done"
    assert not read_update(case.installation).get("health_errors")
    assert not (case.directory / unit).exists() and not case.native.states[unit].endswith(" active")
    assert read_stop(folder) is not None
    assert all(case.native.states[f"com.claudlobby.{fleet}.{name}.service"].endswith(" active")
               for fleet, name in _bots(case) - {("web-app", bot)})


def test_a_bot_taken_out_by_hand_is_named_and_put_back_the_update_goes_in(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    later = case.add_target()
    before, stage = _config(case), updater._application_stage

    def told(store, name, **options):
        """A refusing stage ends as its own process does: its reason on the record, its name in the error."""
        try:
            return stage(store, name, **options)
        except updater.UpdateError as exc:
            updater._keep_stage_error(store, store.load(), name, f"{exc}\n")
            raise updater.UpdateError(f"application stage {name} refused; continue the retained operation") from exc
    monkeypatch.setattr(updater, "_application_stage", told)
    path = case.root / "local/web-app/fleet.yaml"
    whole = path.read_bytes()
    document = yaml.safe_load(whole)
    del document["fleet"]["bots"]["reviewer"]
    document["fleet"]["bots"]["lead"]["manages"].remove("reviewer")
    document["fleet"]["teams"]["project"]["workers"].remove("reviewer")
    path.write_bytes(yaml.safe_dump(document, sort_keys=False).encode())
    said = f"^The update to {later} was refused while it was being prepared: reviewer was taken out of " \
           ".*web-app/fleet.yaml. Taking a bot out isn't supported yet. Put it back. To leave it down, use bot stop. " \
           "Nothing was stopped, and the update was closed. Once that is put right, run host update apply.$"
    for _ in range(2):
        with pytest.raises(updater.UpdateError, match=said):
            updater.apply_or_continue(case.installation, target=later)
    assert _config(case) == before
    path.write_bytes(whole)
    assert updater.apply_or_continue(case.installation, target=later)["job"] == {"dispatch": "started"}
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 3
