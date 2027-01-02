"""The computer run's team intent with a team a person put together: one card, one start, and what is refused.

The computer and the run are tests/test_team_run.py's; the team file and the card are the real ones
(tests/test_team_from_choices.py).
"""

from __future__ import annotations

import ast
from contextlib import closing
import inspect
import json
import os
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import git_update, team_choices, team_from_choices
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.commands.message_write import _opening_body
from claudlobby.commands.setup import kickoff
from claudlobby.git_update import read_update
from claudlobby.plane import team_start
from claudlobby.plane.db import connect, db_file
from claudlobby.plane.identity import resolve_fleet
from claudlobby.plane.owner_source import source_host_uid
from claudlobby.plane.owner_access import AccessDenied, AccessUnavailable
from tests.connected_session import CHANGES, change_connection
from tests.test_plane_owner_setup import ACTOR_UID, ALIAS, FLEET_UID
from tests.test_team_run import Channel, _goal_unsent, _linux, _plans, _replace_record, _run
from tests.test_team_start import GOAL, Started, _stopped

ID, OTHER = "00000000-0000-4000-8000-00000000000a", "11111111-2222-4333-8444-555555555555"


def bot(mark, place, name, **more):
    return {"id": mark, "from": place, "name": name, "voice": None, "model": "sonnet", "job": "", **more}


def choices(**more):
    return {"form": 1, "from": None, "name": "Online store", "mission": "Sell our tea.", "lead": "b1",
            "bots": [bot("b1", "cast.dee", "Dee"), bot("b2", "cast.ivo", "Zoë"), bot("b3", "cast.rhea", "Rhea")], "projects": [], **more}


def asks(team_id=ID, **more):
    return {"choices": choices(**more), "team_id": team_id}


#: What the page adds to ask that the yes also lets the person answer the bots' questions.
ANSWERS = {"form": 2, "answers": True}
ALONE = {"lead": None, "bots": [bot("b1", "cast.nova", "Nova", job="Water the plants.")]}


@pytest.fixture
def computer(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    return computer


def _refusal(computer, intent, channel=None):
    channel = channel or Channel()
    with pytest.raises(StdioRefused) as refused:
        _run(computer, intent, channel)
    return refused.value.code, refused.value.data, channel.cards


def _row(computer):
    with sqlite3.connect(computer.access.path) as conn:
        return json.loads(conn.execute("SELECT payload FROM team_starts ORDER BY created_at DESC").fetchone()[0])


def _file(computer, team="online-store"):
    return yaml.safe_load((computer.root / "local" / team / "fleet.yaml").read_bytes())["fleet"]


def test_a_team_from_choices_starts_on_one_card_and_nothing_is_sent(computer):
    channel = Channel()
    result = _run(computer, asks(), channel)
    record = read_update(computer.case.installation)
    assert result == {"state": "team_starting", "request_id": record["request_id"], "team_id": ID, "team": "online-store"}
    [card] = channel.scopes
    assert channel.cards == ["start_team"] and channel.long and _plans(computer) == []
    assert card["team"] == {"name": "online-store", "shown": "Online store"} and card["mission"] == "Sell our tea."
    assert card["restart"] == [] and card["project"] == "online-store"
    file, row = _file(computer), _row(computer)
    assert file["display_name"] == "Online store" and file["mission"] == "Sell our tea."
    assert (row["goal"], row["mission"], row["team_id"], row["fleet"]) == (None, "Sell our tea.", ID, "online-store")
    assert (computer.projects / "online-store.git").is_dir() and not (computer.projects / "first-project.git").exists()
    computer.case.run_job()
    ids = {"plan_id": card["plan_id"], "request_id": record["request_id"],
           "config_fingerprint": record["config_fingerprint"], "target": record["target"]}
    assert computer.finish(ids, unattended=True)["messages"]["goal"] == {"state": "none"}
    assert computer.card.sent == [] and computer.team()["state"] == "running"
    assert team_start.goalless_start(computer.access, "online-store")["request_id"] == record["request_id"], "its lead may greet"


def _started(computer, **more):
    """A start of the shop up to its finish. Returns its card and what the finish is started with."""
    channel = Channel()
    _run(computer, asks(**more), channel)
    record = read_update(computer.case.installation)
    computer.case.run_job()
    return channel.scopes[0], {"plan_id": channel.scopes[0]["plan_id"], "request_id": record["request_id"],
                               "config_fingerprint": record["config_fingerprint"], "target": record["target"]}


def _may(computer):
    """Who may write and who may answer, for every team; and that nothing else was allowed."""
    held = computer.access.local_action_status()
    assert (held.nudge_grants, held.feedback_grants, held.permission_grants, held.mission_grants) == ((), (), (), ())
    return tuple([(grant.fleet_uid, grant.actor_uid, grant.actor_alias) for grant in grants]
                 for grants in (held.message_grants, held.answer_grants))


def _allow(computer, action, actor=ACTOR_UID, alias=ALIAS):
    """A permission given at the computer before the finish."""
    getattr(computer.access, "allow_" + action)(expected_owner=computer.access.current_grant(), fleet_uid=FLEET_UID,
                                                actor_uid=actor, actor_alias=alias)


THEIRS = [(FLEET_UID, ACTOR_UID, ALIAS)]
OTHERS = ("actor_" + "4" * 32, "human:someone-else")


def test_one_yes_allows_messages_and_answers_when_the_page_asked_and_taking_messages_back_ends_both(computer):
    card, ids = _started(computer, **ANSWERS)
    assert card["answers"] is True and _row(computer)["answers"] is True
    assert "answers" not in _file(computer) and _may(computer) == ([], [])
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    assert _may(computer) == (THEIRS, THEIRS)
    computer.access.revoke_messages(expected_owner=computer.access.current_grant(), fleet_uid=FLEET_UID)
    assert _may(computer) == ([], [])
    computer.finish(ids, unattended=True)
    assert _may(computer) == ([], []), "a finish that runs again gives nothing back"


def test_answers_taken_back_alone_stay_taken_back(computer):
    _, ids = _started(computer, **ANSWERS)
    computer.finish(ids, unattended=True)
    computer.access.revoke_answers(expected_owner=computer.access.current_grant(), fleet_uid=FLEET_UID)
    computer.finish(ids, unattended=True)
    assert _may(computer) == (THEIRS, [])


def test_an_older_page_gets_the_card_of_before_and_messages_alone(computer):
    card, ids = _started(computer)
    assert "answers" not in card and "answers" not in _row(computer)
    computer.finish(ids, unattended=True)
    assert _may(computer) == (THEIRS, [])


def test_a_no_allows_nothing(computer):
    channel = Channel(decline=True)
    assert _refusal(computer, asks(**ANSWERS), channel)[0] == "declined"
    assert channel.scopes[0]["answers"] is True and computer.rows() == [] and _may(computer) == ([], [])


def test_the_yes_to_a_card_without_answers_starts_no_team_with_them(computer):
    plan = team_start.plan_choices(computer.access, asks())
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        team_start.start_team(computer.access, plan["plan_id"], plan["fingerprint"], None, ALIAS, plan["project"], asks(**ANSWERS))
    assert computer.rows() == []


@pytest.mark.parametrize("asked", [True, False], ids=["its card said so", "an older start"])
@pytest.mark.parametrize("cut", ["before the finish", "in the finish", "a later update"])
def test_a_start_that_was_interrupted_gives_what_its_own_card_said(computer, monkeypatch, asked, cut):
    """The page's `{}` finishes it. An older start's row is one that a version before this one wrote."""
    _, ids = _started(computer, **(ANSWERS if asked else {}))
    if cut == "in the finish":
        with monkeypatch.context() as patch:
            patch.setattr(computer.card, "register", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            with pytest.raises(KeyboardInterrupt):
                computer.finish(ids, unattended=True)
        assert _row(computer)["messages"]["state"] == "in_progress" and _may(computer) == ([], [])
    if cut == "a later update":
        _replace_record(computer)
    channel = Channel()
    _run(computer, {}, channel)
    assert channel.cards == ["finish_team"] and channel.scopes[0].get("answers") is (True if asked else None)
    assert _may(computer) == (THEIRS, THEIRS if asked else [])


def test_a_no_to_the_finish_gives_back_nothing_that_was_taken_back(computer):
    _started(computer, **ANSWERS)
    _allow(computer, "messages")
    _allow(computer, "answers")
    computer.access.revoke_answers(expected_owner=computer.access.current_grant(), fleet_uid=FLEET_UID)
    channel = Channel(decline=True)
    assert _refusal(computer, {}, channel)[0] == "declined"
    assert channel.scopes[0]["answers"] is True and _may(computer) == (THEIRS, [])


def test_both_are_written_or_neither(computer, monkeypatch):
    _, ids = _started(computer, **ANSWERS)
    write = type(computer.access)._allow_action_in

    def stops(store, conn, action, *args):
        if action == "answer":
            raise sqlite3.OperationalError("disk I/O error")
        return write(store, conn, action, *args)
    with monkeypatch.context() as patch:
        patch.setattr(type(computer.access), "_allow_action_in", stops)
        with pytest.raises((sqlite3.Error, AccessUnavailable)):
            computer.finish(ids, unattended=True)
    assert _may(computer) == ([], []) and _row(computer)["messages"]["state"] == "in_progress"
    computer.finish(ids, unattended=True)
    assert _may(computer) == (THEIRS, THEIRS)


@pytest.mark.parametrize("held, state, may", [
    (["messages"], "kept", ("other", None)), (["answers"], "kept", (None, "other")),
    (["messages", "answers"], "kept", ("other", "other"))])
def test_a_permission_under_another_name_stays_as_it_is_and_nothing_joins_it(computer, held, state, may):
    _, ids = _started(computer, **ANSWERS)
    for action in held:
        _allow(computer, action, *OTHERS)
    assert computer.finish(ids, unattended=True)["messages"]["state"] == state
    assert _may(computer) == tuple([(FLEET_UID, *OTHERS)] if one else [] for one in may)


def test_messages_already_allowed_under_this_name_go_on_beside_answers_under_another(computer):
    _, ids = _started(computer, **ANSWERS)
    _allow(computer, "messages")
    _allow(computer, "answers", *OTHERS)
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    assert _may(computer) == (THEIRS, [(FLEET_UID, *OTHERS)])


def test_one_bot_alone_starts_without_a_project(computer):
    channel = Channel()
    _run(computer, asks(**ALONE), channel)
    assert channel.scopes[0]["project"] is None and _row(computer)["project"] is None
    assert not computer.projects.exists() or not list(computer.projects.iterdir())
    assert "You work alone" in _file(computer)["bots"]["nova"]["startup_prompt"]


def test_the_choices_that_cannot_be_taken_are_refused_before_a_card(computer):
    before = read_update(computer.case.installation)
    bots = choices()["bots"]
    assert _refusal(computer, asks(name="x" * 61)) == ("too_long", {"field": "name"}, [])
    assert _refusal(computer, asks(bots=[*bots[:2], bot("b3", "cast.rhea", "Owner")])) == (
        "name_reads_as_person", {"field": "name", "bot": "b3"}, [])
    assert _refusal(computer, asks(form=3))[0] == "choices_form"
    assert _refusal(computer, asks(name="\ud800"))[0] == "hidden_text"
    computer.take("shop")
    assert _refusal(computer, asks(projects=["shop"])) == ("project_exists", {"field": "projects"}, [])
    assert read_update(computer.case.installation) == before and computer.rows() == [] and _plans(computer) == []


def test_a_taken_name_gives_the_team_and_its_project_the_next_one(computer):
    computer.take("online-store")
    (computer.root / "local/online-store-2").mkdir(parents=True)
    odd = computer.take("online-store-3")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(odd)], check=True)  # the person's own, never looked into
    with closing(connect(db_file(computer.root))) as conn, conn:
        resolve_fleet(conn, "online-store-4", "2026-12-24T00:00:00+00:00", source_host_uid(computer.root))
    channel = Channel(decline=True)
    assert _refusal(computer, asks(), channel)[0] == "declined"
    assert channel.scopes[0]["team"]["name"] == channel.scopes[0]["project"] == "online-store-5"


def test_records_that_cannot_be_read_start_nothing(computer, monkeypatch):
    def held(conn, kind):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr("claudlobby.plane.identity.aliases_of_kind", held)
    with pytest.raises(AccessUnavailable):  # the page reads `unavailable`
        _run(computer, asks())
    assert computer.rows() == [] and _plans(computer) == []


@pytest.mark.parametrize("change", CHANGES)
def test_a_connection_that_changes_while_the_card_is_open_starts_nothing(computer, change):
    code = "setup_denied" if change == "ended" else "preview_lapsed"
    channel = Channel(during=lambda: change_connection(computer.access, change))
    assert _refusal(computer, asks(), channel)[0] == code
    assert computer.rows() == [] and _plans(computer) == []


@pytest.mark.parametrize("change", ["name", "project", "card", "settings", "account"])
def test_anything_that_changed_while_the_card_was_open_starts_nothing(computer, monkeypatch, change):
    before = read_update(computer.case.installation)

    def changed():
        if change == "name":
            (computer.root / "local/online-store").mkdir(parents=True)
        elif change == "project":
            computer.take("online-store")
        elif change == "card":
            made = team_from_choices.make

            def other(*args, **kwargs):
                result = made(*args, **kwargs)
                result.card["can"].append("Something else.")
                return result
            monkeypatch.setattr(team_from_choices, "make", other)
        elif change == "settings":
            path = computer.case.root / "changed.yaml"
            path.write_text("{}\n")
            monkeypatch.setattr("claudlobby.config.host_override_path", lambda: path)
        else:
            from claudlobby.plane import starter_team
            monkeypatch.setattr(starter_team, "folders", lambda: (computer.projects, computer.home / "another"))
    channel = Channel(during=changed)
    assert _refusal(computer, asks(), channel)[0] == "preview_lapsed" and channel.cards == ["start_team"]
    assert read_update(computer.case.installation) == before and computer.rows() == [] and _plans(computer) == []


def test_the_yes_stands_on_the_account_its_card_showed(computer, monkeypatch):
    """The yes doesn't look at the bots' account again: a look that came out differently (a ``sudo`` that answers late)
    would refuse a good yes as lapsed, and it names no part of what the start does."""
    from claudlobby import runs_as
    plan = team_start.plan_choices(computer.access, asks())
    assert plan["card"]["runs_as"] == {"account": "example", "team_account": False, "administrator": "not_seen"}
    monkeypatch.setattr(runs_as, "facts", lambda: pytest.fail("the yes looked at the account again"))
    team_start.start_team(computer.access, plan["plan_id"], plan["fingerprint"], None, ALIAS, plan["project"], asks())
    assert len(computer.rows()) == 1
    computer.case.run_job()


def test_the_yes_is_for_these_choices_and_this_id(computer):
    plan = team_start.plan_choices(computer.access, asks())
    for asked in (asks(OTHER), asks(mission="Sell coffee."), None):
        with pytest.raises(AccessDenied, match="^preview_lapsed$"):
            team_start.start_team(computer.access, plan["plan_id"], plan["fingerprint"], None, ALIAS, plan["project"], asked)
    assert computer.rows() == []


def test_the_same_yes_again_gives_the_first_start_and_a_new_request_says_it_started(computer):
    plan = team_start.plan_choices(computer.access, asks())
    yes = (computer.access, plan["plan_id"], plan["fingerprint"], None, ALIAS, plan["project"], asks())
    first = team_start.start_team(*yes)
    assert team_start.start_team(*yes) == {"plan_id": plan["plan_id"], "request_id": first["request_id"]}
    assert len(computer.rows()) == 1
    assert _refusal(computer, asks()) == ("already_started", {"team": "online-store", "start": "launching"}, [])
    assert _refusal(computer, asks(OTHER)) == ("busy", {}, [])
    computer.case.run_job()
    assert _refusal(computer, asks()) == ("already_started", {"team": "online-store", "start": "unfinished"}, [])
    assert _refusal(computer, asks(OTHER)) == ("earlier_start_unfinished", {"team": "online-store"}, [])
    computer.finish(first, unattended=True)
    kept, updated = _row(computer), read_update(computer.case.installation)
    for changed in (asks(name="Tea room"), asks(form=3)):  # the id decides, before the choices are looked at
        assert _refusal(computer, changed) == ("already_started", {"team": "online-store", "start": "running"}, [])
    assert (_row(computer), read_update(computer.case.installation), len(computer.rows())) == (kept, updated, 1)
    assert _plans(computer) == [] and not (computer.root / "local/tea-room").exists()
    assert _refusal(computer, asks()) == ("already_started", {"team": "online-store", "start": "running"}, [])
    assert _refusal(computer, asks(OTHER)) == ("team_exists", {}, [])


def test_an_earlier_start_that_waits_for_its_finish_is_named_and_never_finished(computer):
    _goal_unsent(computer)
    assert _refusal(computer, asks()) == ("earlier_start_unfinished", {"team": "web-app"}, [])
    assert computer.card.sent == [] and computer.team()["state"] == "goal_unsent"


def test_a_start_that_was_cleared_does_not_count_and_its_project_is_used_again(computer, monkeypatch):
    make = team_start._make_project

    def stops(path, name):
        make(path, name)
        raise team_start.ProjectUnavailable()
    plan = team_start.plan_choices(computer.access, asks())
    monkeypatch.setattr(team_start, "_make_project", stops)
    yes = (computer.access, plan["plan_id"], plan["fingerprint"], None, ALIAS, plan["project"], asks())
    with pytest.raises(AccessDenied, match="^project_unavailable$"):
        team_start.start_team(*yes)
    assert [state for _, state in computer.rows()] == ["cleared"] and (computer.projects / "online-store.git").is_dir()
    with pytest.raises(AccessDenied, match="^preview_lapsed$"):
        team_start.start_team(*yes)
    monkeypatch.setattr(team_start, "_make_project", make)
    channel = Channel()
    assert _run(computer, asks(), channel)["team"] == channel.scopes[0]["project"] == "online-store"


def _cut_off(computer, monkeypatch, stop):
    """The shop's start, cut off at ``stop`` after its yes. Returns its request id."""
    _stopped(computer, monkeypatch, stop, lambda: _run(computer, asks(), Channel()))
    assert computer.team() == {"state": "none", "line": team_start.NEVER_BEGAN}
    return read_update(computer.case.installation)["request_id"]


def _changed(computer):
    """The person's own words in the shop's new team file."""
    path = computer.root / "local/online-store/fleet.yaml"
    path.write_bytes(path.read_bytes() + b"# mine\n")


def _starts_as_the_first_did(computer, intent):
    """The next press starts the shop under its own name and project, to the end. Returns its card."""
    channel = Channel()
    result = _run(computer, intent, channel)
    assert (result["state"], result["team"], channel.cards) == ("team_starting", "online-store", ["start_team"])
    assert channel.scopes[0]["project"] == "online-store" and channel.long
    assert [state for _request, state in computer.rows()] == ["cleared", "dispatched"]
    computer.case.run_job()
    assert computer.fleets() == {"online-store"} and computer.team()["state"] == "unfinished"
    return channel.scopes[0]


@pytest.mark.parametrize("team_id", [ID, OTHER], ids=["the same id", "a new id"])
@pytest.mark.parametrize("stop", ["after the team file", "after finalizing"])
def test_a_start_that_was_cut_off_is_cleared_by_the_next_one(computer, monkeypatch, stop, team_id):
    _cut_off(computer, monkeypatch, stop)
    assert "kept_file" not in _starts_as_the_first_did(computer, asks(team_id))


@pytest.mark.parametrize("stop", ["after the team file", "after finalizing"])
def test_a_file_changed_after_a_start_was_cut_off_is_kept_and_named_on_the_next_card(computer, monkeypatch, stop):
    request_id = _cut_off(computer, monkeypatch, stop)
    _changed(computer)
    assert _starts_as_the_first_did(computer, asks())["kept_file"] == computer.kept(request_id, "online-store")
    [kept] = (computer.root / "local/online-store").glob("fleet.yaml.set-aside-*")
    assert kept.read_bytes().endswith(b"# mine\n") and not (computer.root / "local/online-store/fleet.yaml").read_bytes().endswith(b"# mine\n")


@pytest.mark.parametrize("team_id", [ID, OTHER], ids=["the same id", "a new id"])
def test_a_start_that_left_a_changed_file_is_started_again(computer, monkeypatch, team_id):
    """Cleared by `host update continue`, it reads failed: only ``again`` passes over it, with any id."""
    request_id = _cut_off(computer, monkeypatch, "after the team file")
    _changed(computer)
    assert git_update.apply_or_continue(computer.case.installation)["dispatch"] == "nothing_pending"
    kept = computer.kept(request_id, "online-store")
    assert computer.team()["state"] == "failed" and computer.team()["kept_file"] == kept
    assert _refusal(computer, asks(team_id)) == ("team_start_failed", {}, [])
    # A no leaves no failed start behind, and the next card still says where the file is.
    assert _refusal(computer, {**asks(team_id), "again": True}, Channel(decline=True))[0] == "declined"
    assert computer.team() == {"state": "none"}
    assert _starts_as_the_first_did(computer, {**asks(team_id), "again": True})["kept_file"] == kept


def test_a_kept_file_that_was_moved_away_leaves_the_name_free(computer, monkeypatch):
    _cut_off(computer, monkeypatch, "after the team file")
    _changed(computer)
    name = team_start.plan_choices(computer.access, asks())["card"]["team"]["name"]
    [kept] = (computer.root / "local/online-store").glob("fleet.yaml.set-aside-*")
    kept.unlink()
    assert name == "online-store" and "kept_file" not in _starts_as_the_first_did(computer, asks())


def test_a_folder_that_holds_anything_else_keeps_its_name(computer, monkeypatch):
    _cut_off(computer, monkeypatch, "after the team file")
    _changed(computer)
    (computer.root / "local/online-store/notes.md").write_text("mine\n")
    channel = Channel()
    assert _run(computer, asks(), channel)["team"] == "online-store-2" and "kept_file" in channel.scopes[0]


def _wire(run):
    """``run(console, answer, read)`` over the run's real channel."""
    (incoming, client), (observer, outgoing) = os.pipe(), os.pipe()
    heard = os.fdopen(observer)
    try:
        console = owner_stdio.OwnerStdio(incoming, outgoing)
        console.hello()
        return run(console, client, lambda: heard.readline())
    finally:
        heard.close()
        for fd in (incoming, client, outgoing):
            os.close(fd)


def _start(console, client, **intent):
    from tests.test_owner_stdio import start, wire
    line = wire(start(console.session_id, update_record=None, **intent))
    writer = threading.Thread(target=os.write, args=(client, line), daemon=True)
    writer.start()
    try:
        return len(line), console.start(computer=True)
    finally:
        os.set_blocking(client, False)


def largest():
    face = "\U0001F600"
    return choices(name=face * 60, mission=face * 500, projects=["a" * 40], bots=[
        bot(f"b{number}", "cast.nova", f"{face * 37}{number:03}", job=face * 300, voice="calm-incident-commander")
        for number in range(1, 16)] + [bot("b16", "cast.rhea", face * 40)])


def test_the_largest_team_goes_the_whole_way(computer):
    """The request, the card and the yes over the real channel, then the start and its records."""
    asked = {"choices": largest(), "team_id": ID}
    plan = team_start.plan_choices(computer.access, asked)
    scope = {**plan["card"], "plan_id": plan["plan_id"], "expires_at": plan["expires_at"]}
    assert plan["expires_at"] - time.time() > owner_stdio.ADMISSION_SECONDS - 60

    def run(console, client, read):
        read()
        size, start = _start(console, client, start_team=asked)
        assert owner_stdio.START_BYTES < size < owner_stdio.CHOICES_BYTES and start["start_team"] == asked
        answers, lines = [], []

        def page():
            lines.append(read())
            card = json.loads(lines[0])
            os.write(client, owner_stdio.wire({"version": 1, "type": "decide", "seq": 2, "session_id": console.session_id,
                "proposal_id": card["proposal_id"], "digest": card["digest"], "approve": True, "actor_alias": ALIAS}))
        thread = threading.Thread(target=page)
        thread.start()
        answers.append(console.approve("start_team", scope, expires_at=plan["expires_at"], long=True))
        thread.join(5)
        proposal = json.loads(lines[0])["proposal"]
        assert answers == [ALIAS] and proposal["scope"] == scope and len(lines[0]) < owner_stdio.CHOICES_BYTES
        assert proposal["expires_at"] - time.time() > owner_stdio.IDLE_SECONDS, "there is time to read it"
        return start["start_team"], answers[0]
    sent, alias = _wire(run)
    team_start.start_team(computer.access, plan["plan_id"], plan["fingerprint"], None, alias, plan["project"], sent)
    row, file = _row(computer), _file(computer, plan["team"])
    assert row["mission"] == file["mission"] == largest()["mission"] and file["display_name"] == largest()["name"]
    computer.case.run_job()
    assert read_update(computer.case.installation)["phase"] == "done" and computer.team()["state"] == "unfinished"


def test_only_a_team_from_choices_may_be_that_long(monkeypatch):
    monkeypatch.setattr(owner_stdio, "START_BYTES", 100)  # no goal reaches the real one

    def run(console, client, read):
        with pytest.raises(StdioRefused, match="^invalid_request$"):
            _start(console, client, start_team={"goal": GOAL})
    _wire(run)
    monkeypatch.undo()
    _wire(lambda console, client, read: _start(console, client, start_team={"goal": GOAL}))
    with pytest.raises(StdioRefused, match="^output_limit$"):
        owner_stdio.OwnerStdio(0, 1).emit("state", state="x" * owner_stdio.OUTPUT_BYTES)


@pytest.mark.parametrize("intent", [
    {"choices": {}}, {"team_id": ID}, {**asks(), "goal": GOAL}, {"choices": [], "team_id": ID}, asks("x"), asks(ID.upper()), asks(None),
    {**asks(), "again": False}, {**asks(), "again": "true"}, {"choices": {}, "again": True}])
def test_a_request_of_another_shape_is_refused(intent):
    assert not owner_stdio._team_intent(intent)
    assert owner_stdio._team_intent({**asks(), "again": True})
    assert owner_stdio._team_intent(asks()) and owner_stdio._team_intent({}) and owner_stdio._team_intent({"goal": GOAL})


@pytest.mark.parametrize("name", ["{{ bot_id }}", "{% raw %}", "{# a #}", "a } b", "{{{", "Zoë's shop", "علی\u200cرضا", "Zoë\u0378"])
def test_the_lead_may_say_its_name(name):
    assert _opening_body(f"Hello, I am {name}.").text


@pytest.mark.parametrize("alone, says", [(False, "You lead this team."), (True, "You work alone, as a team of one.")])
def test_the_greeting_fits_the_team_and_holds_after_a_change(alone, says):
    from claudlobby.composer import _render_startup_prompt
    config = SimpleNamespace(bot_id="lead", name="lead", telegram=None, telegram_group_chat_id=None)
    said = kickoff(alone)
    # Names and mission can change later, so it only says where they are.
    assert f"If your person gave you and the team names, your instructions say them. {says} Its mission, if it has one, is there too." in said
    assert _render_startup_prompt(said, config, config) == said, "nothing in it is left for the template"
    assert "Write each name letter for letter, with every mark." in said
    # With a mission the first question is about it. Without one it asks what to do first, as before.
    assert ("If the team has a mission, say in one sentence what you take it to be, and ask the one question whose answer "
            "lets the work on it begin. If it has none, ask them what they want "
            f"{'you' if alone else 'the team'} to do first.") in said
    assert "Do not start on it by yourself." in said and "in two or three short, plain sentences" in said


def _codes(module):
    """Every code that ``module`` refuses choices with."""
    calls = [node for node in ast.walk(ast.parse(inspect.getsource(module))) if isinstance(node, ast.Call)
             and getattr(node.func, "id", None) in ("ChoicesRefused", "refused")]
    return {node.args[0].value for node in calls if isinstance(node.args[0], ast.Constant)}


def test_the_website_has_every_code_and_no_other():
    from tests.front_end_contract import load
    listed = load("runs/choices")["cases"]["every-code"]["codes"]
    assert set(listed) == _codes(team_choices) and all(listed.values())
