"""A further team from the workspace on a computer that has one: the computer run with choices of form 3.

The first team is started and finished by the computer run, with the updater's own stages (``joining`` in tests/test_team_bot.py).
What the card shows of a team, and forms 1 and 2, are in tests/test_team_run_choices.py. The tests of the person's name let the
finish reach this computer's own records, which every other test stands in for.
"""
from contextlib import closing
import json
import sqlite3

import pytest

from claudlobby import git_update, team_add
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import read_update
from claudlobby.plane import team_projects, team_start
from claudlobby.plane.db import connect, connect_ro, db_file
from claudlobby.plane.identity import lookup, resolve
from claudlobby.runtime_admission import RuntimeIdentity
from tests import test_team_projects as projects
from tests.connected_session import change_connection
from tests.test_plane_owner_setup import ALIAS
from tests.test_team_bot import TEAM, joining
from tests.test_team_run import Channel, _run
from tests.test_team_start import _stopped
from tests.test_team_run_choices import OTHER, _refusal, asks, bot, computer  # noqa: F401
from tests.test_team_answer import tmp_path  # noqa: F401

THIRD = "22222222-3333-4444-8555-666666666666"
#: The finish's real reach, before any test stands in for it.
EFFECTS = guide._CardEffects


def tea(team_id=OTHER, **more):
    return asks(team_id, **{"form": 3, "answers": False, "name": "Tea room", **more})


@pytest.fixture
def first(computer, monkeypatch):  # noqa: F811
    return joining(computer, monkeypatch)


def _begun(computer, intent):  # noqa: F811
    """A start up to its finish: its card, and what the finish is started with."""
    channel = Channel()
    _run(computer, intent, channel)
    assert computer.case.run_job()["phase"] == "done"
    record = read_update(computer.case.installation)
    return channel.scopes[0], {"plan_id": channel.scopes[0]["plan_id"], "request_id": record["request_id"],
                               "config_fingerprint": record["config_fingerprint"], "target": record["target"]}


def _here(computer):  # noqa: F811
    """What a start that is refused must leave as it was."""
    return (read_update(computer.case.installation), computer.fleets(), dict(computer.case.native.states),
            [row for row in computer.rows() if row[1] != "cleared"], sorted(path.name for path in (computer.root / "local").iterdir()))


def test_a_second_team_starts_beside_the_first_on_one_card(first):
    computer = first.computer  # noqa: F811
    before = _here(computer)
    # A page that doesn't ask in this form gets the answer it always got.
    for old in (asks(OTHER, name="Tea room"), asks(OTHER, name="Tea room", form=2, answers=True)):
        assert _refusal(computer, old) == ("team_exists", {}, [])
    assert _here(computer) == before
    states, channel = dict(computer.case.native.states), Channel()
    result = _run(computer, tea(answers=True), channel)
    record = read_update(computer.case.installation)
    assert result == {"state": "team_starting", "request_id": record["request_id"], "team_id": OTHER, "team": "tea-room"}
    (card,) = channel.scopes
    assert channel.cards == ["start_team"] and channel.long and card["answers"] is True
    assert card["team"] == {"name": "tea-room", "shown": "Tea room"} and card["project"] == "tea-room"
    assert sorted((row["fleet"], row["bot"], row["step"]) for row in card["restart"]) == [
        (TEAM, name, "none") for name in ("dee", "rhea", "zoe")]
    assert card["names"] == {"teams": {TEAM: "Online store"},
                             "bots": {f"{TEAM}/dee": "Dee", f"{TEAM}/rhea": "Rhea", f"{TEAM}/zoe": "Zo\u00eb"}}
    assert computer.case.native.states == states, "nothing stops before the updater has everything ready"
    assert _refusal(computer, tea(THIRD)) == ("busy", {}, [])

    done = computer.case.run_job()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and computer.fleets() == {TEAM, "tea-room"}
    assert all(computer.case.native.states[f"com.claudlobby.{team}.{name}.service"].endswith(" active")
               for team in (TEAM, "tea-room") for name in ("dee", "rhea", "zoe"))
    # Both starts stand, each under its own id; another waits until this one is finished.
    assert _refusal(computer, asks()) == ("already_started", {"team": TEAM, "start": "running"}, [])
    assert _refusal(computer, tea()) == ("already_started", {"team": "tea-room", "start": "unfinished"}, [])
    assert _refusal(computer, tea(THIRD)) == ("earlier_start_unfinished", {"team": "tea-room"}, [])
    computer.finish({"plan_id": card["plan_id"], "request_id": record["request_id"],
                     "config_fingerprint": record["config_fingerprint"], "target": record["target"]}, unattended=True)
    assert computer.team()["state"] == "running" and _refusal(computer, asks(THIRD)) == ("team_exists", {}, [])
    code, _, cards = _refusal(computer, tea(THIRD, name="Third"), channel := Channel(decline=True))
    assert (code, cards) == ("declined", ["start_team"])
    assert {row["fleet"] for row in channel.scopes[0]["restart"]} == {TEAM, "tea-room"}


def test_with_no_team_here_this_form_starts_the_first_one(computer):  # noqa: F811
    code, _, cards = _refusal(computer, asks(form=3, answers=False), channel := Channel(decline=True))
    (card,) = channel.scopes
    assert (code, cards) == ("declined", ["start_team"]) and card["restart"] == [] and not {"names", "answers"} & card.keys()


def test_a_team_called_like_the_new_one_goes_by_its_short_name(first):
    assert _refusal(first.computer, tea(name="Online Store"), channel := Channel(decline=True))[0] == "declined"
    (card,) = channel.scopes
    assert card["team"] == {"name": f"{TEAM}-2", "shown": "Online Store"}
    assert card["names"]["teams"] == {} and card["names"]["bots"][f"{TEAM}/dee"] == "Dee"


def _limit(first):
    folder = first.folder / "dee/data"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".limit").write_text("1 2 limit - 1\nsession\n3am\n")


def _breaks(*_args, **_kwargs):
    raise RuntimeError("synthetic")


IN_THE_WAY = {
    "bot_waiting": lambda first, patch: _limit(first),
    "bot_signed_out": lambda first, patch: patch.setattr(team_add, "signed_out_bots", lambda _snapshot: [f"{TEAM}/dee"]),
    "unpublished_changes": lambda first, patch: first.file.write_bytes(first.file.read_bytes() + b"# by hand\n"),
    "recording_off": lambda first, patch: patch.setenv("PLANE_EMIT_DISABLED", "1"),
    "prefix_taken": lambda first, patch: patch.setattr(team_add, "_own_prefix", _taken),
    "too_many_restarts": lambda first, patch: patch.setattr(team_projects, "RESTART_LIMIT", 2),
    "busy": lambda first, patch: patch.setattr(git_update, "clear_unfinalized_addition", _closed)}


def _closed(*_args, **_kwargs):
    raise git_update.UpdateError("synthetic: the last update was closed, and a bot is down")


def _taken(_current, _team):
    raise team_add.TeamAddRefused("prefix_taken", "synthetic")


@pytest.mark.parametrize("code", IN_THE_WAY)
def test_what_stands_in_the_way_is_told_while_every_bot_still_runs(first, monkeypatch, code):
    before = _here(first.computer)
    with monkeypatch.context() as patch:
        IN_THE_WAY[code](first, patch)
        assert _refusal(first.computer, tea()) == (code, {}, [])
    assert _here(first.computer) == before


@pytest.mark.parametrize("why", [RuntimeError("synthetic"), team_add.TeamAddRefused("team_file", "synthetic")])
def test_a_team_here_that_cannot_be_read_is_told_as_that(first, monkeypatch, why):
    def fails(*_args):
        raise why
    with monkeypatch.context() as patch:
        patch.setattr(team_add, "_own_prefix", fails)
        assert _refusal(first.computer, tea()) == ("unreadable", {}, [])


@pytest.mark.parametrize("code", ["bot_waiting", "unpublished_changes", "recording_off"])
def test_what_came_up_while_the_card_was_open_is_told_and_nothing_stops(first, monkeypatch, code):
    before = _here(first.computer)
    with monkeypatch.context() as patch:
        channel = Channel(during=lambda: IN_THE_WAY[code](first, patch))
        assert _refusal(first.computer, tea(), channel) == (code, {}, ["start_team"])
    assert _here(first.computer) == before


def test_a_bot_that_would_restart_without_being_on_the_card_ends_the_start(first, monkeypatch):
    """One that was stopped when the card was made, and runs again by the yes."""
    before, real = _here(first.computer), team_projects.restarting
    with monkeypatch.context() as patch:
        patch.setattr(team_projects, "restarting", lambda *args: [row for row in real(*args) if row["bot"] != "rhea"])
        channel = Channel(during=lambda: patch.setattr(team_projects, "restarting", real))
        assert _refusal(first.computer, tea(), channel) == ("preview_lapsed", {}, ["start_team"])
    assert {row["bot"] for row in channel.scopes[0]["restart"]} == {"dee", "zoe"}
    after = _here(first.computer)  # the update before stands again, with a note on its render, which is retired by then
    assert after[0]["request_id"] == before[0]["request_id"] and after[1:] == before[1:]


@pytest.mark.parametrize("change,code", [("ended", "setup_denied"), ("another person", "preview_lapsed")])
def test_a_yes_from_a_connection_that_changed_meanwhile_starts_nothing(first, change, code):
    before = _here(first.computer)
    channel = Channel(during=lambda: change_connection(first.computer.access, change))
    assert _refusal(first.computer, tea(), channel) == (code, {}, ["start_team"])
    assert _here(first.computer) == before


def test_of_two_open_cards_only_the_later_one_can_start(first):
    computer = first.computer  # noqa: F811
    before = _here(computer)
    channel = Channel(during=lambda: _refusal(computer, tea(THIRD, name="Third"), Channel(decline=True)))
    assert _refusal(computer, tea(), channel) == ("preview_lapsed", {}, ["start_team"])
    assert _here(computer) == before


def test_a_start_that_was_cut_off_leaves_the_first_team_and_the_next_press_goes_on(first, monkeypatch):
    computer = first.computer  # noqa: F811
    stands, states = computer.team(), dict(computer.case.native.states)
    _stopped(computer, monkeypatch, "after the team file", lambda: _run(computer, tea(), Channel()))
    assert computer.team() == stands and stands["state"] == "running" and computer.case.native.states == states
    _begun(computer, tea())
    assert computer.fleets() == {TEAM, "tea-room"} and computer.team()["state"] == "unfinished"


def test_a_project_that_a_team_here_has_by_now_goes_to_no_other(computer, monkeypatch):  # noqa: F811
    """A start that stopped left the project behind, and the first team took it up. Nobody has worked in it yet."""
    _stopped(computer, monkeypatch, "after the project folder", lambda: _run(computer, asks(projects=["tea-room"]), Channel()))
    joining(computer, monkeypatch, projects=["tea-room"])
    assert _refusal(computer, tea(projects=["tea-room"])) == ("project_exists", {"field": "projects"}, [])
    assert _refusal(computer, tea(), channel := Channel(decline=True))[0] == "declined"
    assert channel.scopes[0]["team"]["name"] == channel.scopes[0]["project"] == "tea-room-2", "both always have one name"


def test_a_new_project_is_never_the_one_that_another_team_has_and_adding_it_shares_it(first):
    computer = first.computer  # noqa: F811
    _, ids = _begun(computer, tea())
    computer.finish(ids, unattended=True)
    computer.case.native.package = computer.case.package(computer.computer.revision)

    def asked(intent):
        channel = projects.Channel(decline=True)
        with pytest.raises(StdioRefused) as refused:
            projects._project(computer, intent, "tea-room", channel, fleet=TEAM)
        return refused.value.code, channel.cards
    assert asked("new_project") == ("project_exists", [])
    assert asked("add_project") == ("declined", ["add_project"])


def test_an_earlier_start_that_no_finish_can_take_up_is_passed_over(first):
    """The second team was started by one person and never finished; now the computer is connected for another."""
    computer = first.computer  # noqa: F811
    _begun(computer, tea())
    assert _refusal(computer, tea(THIRD, name="Third")) == ("earlier_start_unfinished", {"team": "tea-room"}, [])
    change_connection(computer.access, "another person")
    assert _refusal(computer, tea(THIRD, name="Third"), Channel(decline=True)) == ("declined", {}, ["start_team"])
    assert _refusal(computer, asks(THIRD, name="Third")) == ("earlier_start_unfinished", {"team": "tea-room"}, [])


# ---- the person's name


@pytest.fixture
def known(computer, monkeypatch):  # noqa: F811
    """The first team, finished with the finish's real reach: its person is ``ALIAS`` here."""
    installation = computer.case.installation
    identity = RuntimeIdentity(installation.cli, installation.native, "", installation, computer.computer.revision)
    monkeypatch.setattr(RuntimeIdentity, "current", classmethod(lambda cls: identity))
    monkeypatch.setattr(guide, "_CardEffects", EFFECTS)
    run = joining(computer, monkeypatch)
    assert _kept(computer, TEAM)["alias"] == ALIAS
    return run


def _rows(computer):  # noqa: F811
    with closing(sqlite3.connect(computer.access.path)) as conn:
        return {json.loads(payload)["fleet"]: (request_id, json.loads(payload)) for request_id, payload in conn.execute(
            "SELECT request_id, payload FROM team_starts WHERE state != 'cleared'")}


def _kept(computer, team):  # noqa: F811
    return _rows(computer)[team][1]["messages"]


def _change(computer, team, change):  # noqa: F811
    request_id, payload = _rows(computer)[team]
    change(payload)
    with closing(sqlite3.connect(computer.access.path)) as conn, conn:
        conn.execute("UPDATE team_starts SET payload=? WHERE request_id=?", (json.dumps(payload), request_id))


def _recorded(computer, alias):  # noqa: F811
    with closing(connect_ro(db_file(computer.root))) as conn:
        return lookup(conn, "actor", alias)


def _may(computer):  # noqa: F811
    """Who may write to each team, by the team's id."""
    return {grant.fleet_uid: (grant.actor_uid, grant.actor_alias) for grant in computer.access.local_action_status().message_grants}


def _second(computer, **more):  # noqa: F811
    _, ids = _begun(computer, tea(**more))
    return computer.finish(ids, unattended=True)["messages"]


def test_a_person_keeps_their_name_and_taking_messages_back_in_one_team_leaves_the_other(known):
    computer = known.computer  # noqa: F811
    messages = _second(computer, answers=True)
    assert (messages["state"], messages["alias"], messages["renamed"]) == ("allowed", ALIAS, False)
    one, two = _kept(computer, TEAM), _kept(computer, "tea-room")
    assert one["actor_uid"] == two["actor_uid"] == _recorded(computer, ALIAS) and one["fleet_uid"] != two["fleet_uid"]
    theirs = (one["actor_uid"], ALIAS)
    assert _may(computer) == {one["fleet_uid"]: theirs, two["fleet_uid"]: theirs}
    answers = computer.access.local_action_status().answer_grants
    assert [grant.fleet_uid for grant in answers] == [two["fleet_uid"]], "the first team's card said nothing of answers"
    computer.access.revoke_messages(expected_owner=computer.access.current_grant(), fleet_uid=one["fleet_uid"])
    assert _may(computer) == {two["fleet_uid"]: theirs}
    assert [grant.fleet_uid for grant in computer.access.local_action_status().answer_grants] == [two["fleet_uid"]]


@pytest.mark.parametrize("change,alias", [("the same person", ALIAS), ("another person", f"{ALIAS}-2")])
def test_after_the_computer_was_connected_again_the_name_is_kept_for_the_same_person_alone(known, change, alias):
    change_connection(known.computer.access, change)
    messages = _second(known.computer)
    assert (messages["state"], messages["alias"], messages["renamed"]) == ("allowed", alias, alias != ALIAS)


UNPROVEN = {
    "the first start allowed nothing": lambda row: row["messages"].update(state="kept"),
    "another pairing approved it": lambda row: row.update(owner_revision=999),
    "no pairing is known": lambda row: row.pop("owner_revision"),
    "its rights are for another id": lambda row: row["messages"].update(actor_uid="actor_" + "9" * 32),
    "it has no id": lambda row: row["messages"].update(actor_uid=None),
    "the name was first heard of elsewhere": lambda row: row["messages"].update(fleet_uid="fleet_" + "9" * 32)}


@pytest.mark.parametrize("missing", UNPROVEN)
def test_a_name_that_is_not_proven_theirs_is_numbered_and_the_team_starts(known, missing):
    _change(known.computer, TEAM, UNPROVEN[missing])
    messages = _second(known.computer)
    assert (messages["state"], messages["alias"], messages["renamed"]) == ("allowed", f"{ALIAS}-2", True)
    assert _kept(known.computer, "tea-room")["actor_uid"] == _recorded(known.computer, f"{ALIAS}-2") != _recorded(known.computer, ALIAS)


@pytest.mark.parametrize("change", ["UPDATE identity_registry SET uid='actor_other' WHERE kind='actor' AND uid=?",
                                    "UPDATE events SET event='project_merged' WHERE event='operator_first_seen' AND subject_uid=?"])
def test_a_name_is_theirs_only_under_the_id_that_the_records_first_heard_of_there(known, change):
    computer = known.computer  # noqa: F811
    uid = _recorded(computer, ALIAS)
    assert team_start.own_names(computer.access) == {ALIAS: uid}
    with closing(connect(db_file(computer.root))) as conn, conn:
        assert conn.execute(change, (uid,)).rowcount == 1
    assert team_start.own_names(computer.access) == {}


def test_a_start_whose_connection_changed_gives_nobody_a_name(known):
    _, ids = _begun(known.computer, tea())
    before = _may(known.computer)
    change_connection(known.computer.access, "the same person")
    assert known.computer.finish(ids, unattended=True)["messages"]["state"] == "stale"
    assert _kept(known.computer, "tea-room").get("actor_uid") is None and _may(known.computer).keys() <= before.keys()


def test_a_name_that_cannot_be_looked_up_is_numbered_and_the_team_starts(known, monkeypatch):
    monkeypatch.setattr(team_start, "allowed_starts", _breaks)
    assert _second(known.computer)["alias"] == f"{ALIAS}-2"


def test_a_start_in_another_form_numbers_the_name_as_before(known):
    _, ids = _begun(known.computer, tea())
    _change(known.computer, "tea-room", lambda row: row.pop("beside"))
    assert known.computer.finish(ids, unattended=True)["messages"]["alias"] == f"{ALIAS}-2"


@pytest.mark.parametrize("where", ["in the new team", "in another one"])
def test_a_person_whose_name_a_bot_has_gets_a_numbered_one(known, where):
    more = {}
    if where == "in the new team":
        more["bots"] = [bot("b1", "cast.dee", "Dee"), bot("b2", "cast.ivo", "Ada Lovelace"), bot("b3", "cast.rhea", "Rhea")]
    else:
        with closing(connect(db_file(known.computer.root))) as conn, conn:
            resolve(conn, "actor", "bot:elsewhere/ada-lovelace", now="2026-12-24T00:00:00+00:00")
    assert _second(known.computer, **more)["alias"] == f"{ALIAS}-2"


def test_a_finish_that_goes_on_after_the_name_went_to_another_id_takes_another_name(known, monkeypatch):
    computer = known.computer  # noqa: F811
    _, ids = _begun(computer, tea())

    def dies(*_args):
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(EFFECTS, "register", dies)
        with pytest.raises(KeyboardInterrupt):
            computer.finish(ids, unattended=True)
    kept, theirs = _kept(computer, "tea-room"), _recorded(computer, ALIAS)
    assert (kept["state"], kept["alias"], kept["actor_uid"]) == ("in_progress", ALIAS, theirs)
    somebody = "actor_" + "9" * 32
    with closing(connect(db_file(computer.root))) as conn, conn:
        conn.execute("UPDATE identity_registry SET uid=? WHERE kind='actor' AND alias=?", (somebody, ALIAS))
    messages = computer.finish(ids, unattended=True)["messages"]
    assert (messages["state"], messages["alias"], messages["renamed"]) == ("allowed", f"{ALIAS}-2", True)
    two = _kept(computer, "tea-room")
    assert _may(computer)[two["fleet_uid"]] == (_recorded(computer, f"{ALIAS}-2"), f"{ALIAS}-2") and somebody not in json.dumps(_rows(computer))
