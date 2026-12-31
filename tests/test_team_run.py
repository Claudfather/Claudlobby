"""The computer run's team intent: the first team on a started computer, asked from the workspace.

The computer is tests/test_team_start.py's `Started` (started by the computer run, Claude linked, the
finish's reach a FakeCard, the computer's own waiter recorded instead of started). The run's cards go
through the typed guide's consent to a stand-in channel that records each card and answers it.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import read_update
from claudlobby.plane import team_start
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.plane.owner_setup import OwnerSetup, SetupEngine
from claudlobby.plane.provider_signin import _names
from claudlobby.plane.starter_team import first_team_source
from tests.connected_session import CHANGES, change_connection
from tests.test_owner_computer_run import Computer
from tests.test_plane_owner_setup import ALIAS
from tests.test_team_start import GOAL, Started, _sent_once, _stopped

#: The start card's keys: plan_team's whole card, with its plan id and expiry.
CARD = {"goal", "fleet", "project", "team", "plan_id", "expires_at"}


class Channel:
    """The typed channel's side the run calls: every card recorded with its scope, then answered."""

    def __init__(self, *, answer=ALIAS, decline=False, during=None):
        self.answer, self.decline, self.during = answer, decline, during
        self.cards, self.scopes, self.expiries = [], [], []

    def approve(self, action, scope, *, original=True, expires_at=None, long=False, beside=None):
        self.long, self.beside = long, beside
        self.cards.append(action)
        self.scopes.append(scope)
        self.expiries.append(expires_at)
        if self.during is not None:
            self.during()
        if self.decline:
            raise StdioRefused("declined")
        return self.answer

    def emit(self, kind, **body):
        pytest.fail("the team run sent a state")

    def check_cancel(self):
        pass


def _linux(monkeypatch):
    from claudlobby.plane import owner_setup
    monkeypatch.setattr(owner_setup, "_linux", lambda: True)


def _run(computer, intent, channel=None, **kwargs):
    channel = channel or Channel()
    computer.channel = channel
    result = guide.run_computer(SimpleNamespace(update_record=None, start_team=intent, **kwargs),
                                computer.computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                                profile=computer.computer.profile)
    return result.data


def _refused(computer, intent, code, channel=None, **kwargs):
    """The run refuses ``code`` before any card."""
    channel = channel or Channel()
    with pytest.raises(StdioRefused, match=f"^{code}$"):
        _run(computer, intent, channel, **kwargs)
    assert channel.cards == []


def _plans(computer):
    with sqlite3.connect(computer.access.path) as conn:
        return conn.execute("SELECT plan_id FROM team_plans").fetchall() if "team_plans" in _names(conn) else []


@pytest.fixture
def started(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    _linux(monkeypatch)
    return computer


def test_the_team_run_starts_a_team_on_one_card(started):
    """One card, plan_team's whole card; a yes starts the team and answers team_starting at once."""
    computer = started
    before = read_update(computer.case.installation)["request_id"]
    channel = Channel()
    result = _run(computer, {"goal": GOAL}, channel)
    record = read_update(computer.case.installation)
    assert record["request_id"] != before and record.get("addition_scope") is not None
    assert result == {"state": "team_starting", "request_id": record["request_id"]}
    assert channel.cards == ["start_team"]
    assert computer.rows() == [(record["request_id"], "dispatched")] and _plans(computer) == []
    assert [data["request_id"] for data in computer.waiters] == [record["request_id"]]
    assert computer.team() == {"state": "launching", "request_id": record["request_id"]}
    # The computer's own finish, once the addition is done, sends the card's goal under the card's name.
    computer.case.run_job()
    ids = {"plan_id": channel.scopes[0]["plan_id"], "request_id": record["request_id"],
           "config_fingerprint": record["config_fingerprint"], "target": record["target"]}
    assert computer.finish(ids, unattended=True)["messages"]["state"] == "allowed"
    _sent_once(computer)
    assert computer.card.registered == [ALIAS]
    # A team started with a goal has no opening: its lead cannot message the person first.
    from claudlobby import message_context
    with pytest.raises(message_context.NotGoallessStart):
        message_context.team_opening(computer.root, "web-app")


def test_the_start_card_is_the_plans_whole_card(started, monkeypatch):
    """The goal word for word, the team, the project folder, the team's owner, can, asks_first and members,
    the plan id and the plan's expiry; the card never outlives the plan."""
    computer = started
    plans = []
    plan_team = team_start.plan_team
    monkeypatch.setattr(team_start, "plan_team", lambda *args, **kwargs: plans.append(plan_team(*args, **kwargs)) or plans[-1])
    goal = "Write the README in Català, 日本語 and emoji 🙂, then stop"
    channel = Channel(decline=True)
    with pytest.raises(StdioRefused, match="^declined$"):
        _run(computer, {"goal": goal}, channel)
    [plan], [scope] = plans, channel.scopes
    assert set(scope) == CARD and scope == {**plan["card"], "plan_id": plan["plan_id"], "expires_at": plan["expires_at"]}
    assert scope["goal"] == goal and scope["fleet"] == first_team_source()["fleet"]
    assert scope["project"] == "~/claudfather-projects/first-project.git" and plan["project"] == "first-project"
    assert first_team_source()["projects"] == "claudfather-projects"
    assert set(scope["team"]) == {"owner", "can", "asks_first", "members"}
    assert [member["id"] for member in scope["team"]["members"]] == ["lead", "engineer", "reviewer"]
    assert scope["team"]["can"] and scope["team"]["asks_first"]
    assert "fingerprint" not in scope, "the plan's fingerprint stays on the computer"
    assert channel.expiries == [plan["expires_at"]]


@pytest.mark.parametrize("ending", ["declined", "expired", "cancelled", "disconnected"])
def test_no_yes_clears_the_plan_and_starts_nothing(started, ending):
    """A no, no answer, or a run that ends on its card: the plan is cleared and nothing else is written."""
    computer = started
    record = read_update(computer.case.installation)
    seen = []

    def ended():
        seen.append(len(_plans(computer)))
        raise StdioRefused(ending)
    with pytest.raises(StdioRefused) as refused:
        _run(computer, {"goal": GOAL}, Channel(during=ended))
    assert refused.value.code == ending and seen == [1], "the plan was kept while its card was open"
    assert _plans(computer) == [] and computer.rows() == []
    assert read_update(computer.case.installation) == record
    assert not (computer.root / "local/web-app").exists() and not (computer.projects / 'first-project.git').exists()
    assert computer.team() == {"state": "none"} and computer.state() == "started"


@pytest.mark.parametrize("change", CHANGES)
def test_a_connection_that_changes_while_the_card_is_open_starts_nothing(started, change):
    computer = started
    record = read_update(computer.case.installation)
    code = "setup_denied" if change == "ended" else "preview_lapsed"
    with pytest.raises(StdioRefused, match=f"^{code}$"):
        _run(computer, {"goal": GOAL}, Channel(during=lambda: change_connection(computer.access, change)))
    assert _plans(computer) == [] and computer.rows() == [] and computer.waiters == []
    assert read_update(computer.case.installation) == record and computer.card.sent == []


def _goal_unsent(computer):
    """A team started by the run whose finish never ran: its waiter is recorded, never started."""
    result = _run(computer, {"goal": GOAL})
    done = computer.case.run_job()
    assert done["phase"] == "done" and computer.team() == {"state": "goal_unsent", "request_id": result["request_id"]}
    return result["request_id"]


def _changed_and_cleared(computer, monkeypatch):
    """A start cut off before it was handed over, whose team file the person then changed, and which
    `host update continue` cleared. Returns where the file is, as it is named."""
    from claudlobby import git_update
    _stopped(computer, monkeypatch, "after the team file")
    request_id, path = read_update(computer.case.installation)["request_id"], computer.root / "local/web-app/fleet.yaml"
    path.write_bytes(path.read_bytes() + b"# mine\n")
    assert git_update.apply_or_continue(computer.case.installation)["dispatch"] == "nothing_pending"
    kept = computer.kept(request_id)
    assert computer.team() == {"state": "failed", "request_id": request_id, "kept_file": kept,
                               "line": f"The team file was changed after its start stopped; it was kept at {kept}.",
                               "bots": []}
    return kept


def _refusal_setup(computer, refusal, monkeypatch):
    """Make the started computer one that refuses ``refusal``; returns the goal to send."""
    from claudlobby.plane import owner_access, owner_setup
    root = computer.root
    goal = GOAL
    if refusal == "not_here":
        monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    elif refusal == "not_linked":
        (root / ".env").write_text("# no sign-in line\n")
    elif refusal == "team_exists":
        _goal_unsent(computer)
        computer.finish({**_last_ids(computer)}, unattended=True)
        computer.waiters.clear()
    elif refusal == "busy":
        computer.held = team_start._planning(root)
        computer.held.__enter__()
    elif refusal == "setup_denied":
        monkeypatch.setattr(owner_access.OwnerAccess, "_grant", lambda self, conn: None)
    elif refusal == "goal_format":
        goal = "One paragraph,\tthen a tab"
    elif refusal == "project_exists":  # no project name can be free: the projects folder is not a plain folder
        elsewhere = computer.home.parent / "elsewhere"
        elsewhere.mkdir()
        computer.projects.rmdir()  # the folders card made it
        computer.projects.symlink_to(elsewhere)
    elif refusal == "team_start_failed":
        _changed_and_cleared(computer, monkeypatch)
    return goal


def _replace_record(computer):
    """A later update's record in place of the start's, as the updater leaves it (written directly: the
    fixture's native layer cannot run an update over bot units)."""
    record = read_update(computer.case.installation)
    later = {**{key: value for key, value in record.items() if key != "addition_scope"},
             "request_id": "00000000-0000-4000-8000-00000000000a"}
    path = computer.case.installation.data_root / "state" / "update.json"
    path.write_bytes(json.dumps(later, sort_keys=True, separators=(",", ":")).encode())
    assert read_update(computer.case.installation) == later
    return later


def _last_ids(computer):
    record = read_update(computer.case.installation)
    with sqlite3.connect(computer.access.path) as conn:
        plan_id = conn.execute("SELECT plan_id FROM team_starts WHERE request_id=?", (record["request_id"],)).fetchone()[0]
    return {"plan_id": plan_id, "request_id": record["request_id"], "config_fingerprint": record["config_fingerprint"],
            "target": record["target"]}


@pytest.mark.parametrize("refusal", ["not_here", "not_linked", "team_exists", "busy", "setup_denied",
                                     "goal_format", "project_exists", "team_start_failed"])
def test_team_run_refusals_before_any_card(started, monkeypatch, refusal):
    """Each refusal is decided before the card: no card, no plan left, no start, no record changed."""
    computer = started
    goal = _refusal_setup(computer, refusal, monkeypatch)
    record, rows = read_update(computer.case.installation), computer.rows()
    channel = Channel()
    try:
        with pytest.raises(StdioRefused) as refused:
            _run(computer, {"goal": goal}, channel)
    finally:
        if refusal == "busy":
            computer.held.__exit__(None, None, None)
    assert refused.value.code == refusal and refused.value.data == {}
    assert channel.cards == [] and _plans(computer) == [] and computer.waiters == []
    assert read_update(computer.case.installation) == record and computer.rows() == rows


@pytest.mark.parametrize("goal", [" leading space", "trailing space ", "two\nparagraphs", "a next-line\u0085break",
                                  "a delete\x7fcharacter", "a line\u2028separator", "a paragraph\u2029separator",
                                  "a \u202edirection override", "a lone \ud800 surrogate", "private \ue000 use",
                                  "an unassigned \u0378 code point"])
def test_a_goal_the_team_file_cannot_carry_refuses_goal_format(started, goal):
    _refused(started, {"goal": goal}, "goal_format")
    assert _plans(started) == []


def test_a_zero_width_joiner_keeps_an_emoji_sequence_whole(started):
    goal = "Make a page for \U0001F469\u200d\U0001F4BB makers"
    channel = Channel(decline=True)
    with pytest.raises(StdioRefused, match="^declined$"):
        _run(started, {"goal": goal}, channel)
    assert channel.scopes[0]["goal"] == goal


def test_the_card_s_lines_rest_on_the_library_and_never_on_the_goal(started, monkeypatch):
    """A goal that says what a line rests on never makes that line hold: can and asks_first read the
    bots' own rules, not the mission that carries the goal."""
    from claudlobby.plane import team_words
    monkeypatch.setattr(team_words, "CAN", (*team_words.CAN,
        ("Follows the zebra rule.", (("mission", "follow the zebra rule"),)),
        ("Follows the told zebra rule.", (("told", "follow the zebra rule"),)),
        ("Uses version control.", (("told", "commit each change separately"),))))
    channel = Channel(decline=True)
    with pytest.raises(StdioRefused, match="^declined$"):
        _run(started, {"goal": "Always follow the zebra rule"}, channel)
    can = channel.scopes[0]["team"]["can"]
    assert "Uses version control." in can and not any("zebra" in line for line in can)


def test_a_team_launching_or_added_refuses_before_any_plan(started):
    """Busy while the start is in flight, team_exists once its team runs: refused before any plan, so
    nothing is cleared or written."""
    computer = started
    result = _run(computer, {"goal": GOAL})
    rows = computer.rows()
    _refused(computer, {"goal": GOAL}, "busy")
    computer.case.run_job()
    _refused(computer, {"goal": GOAL}, "team_exists")
    assert computer.rows() == rows and _plans(computer) == []
    assert computer.team() == {"state": "goal_unsent", "request_id": result["request_id"]}


def test_a_start_whose_mark_was_lost_stays_added(started):
    """Handed to the updater with its row left prepared (its mark lost), then a later update's record: the
    team run refuses team_exists before any plan, and no plan's clearing ever clears that start."""
    from claudlobby.plane.owner_access import AccessDenied
    computer = started
    request_id = _goal_unsent(computer)
    with sqlite3.connect(computer.access.path) as conn:
        conn.execute("UPDATE team_starts SET state='prepared' WHERE request_id=?", (request_id,))
    _replace_record(computer)
    assert computer.state() == "team_added" and computer.rows() == [(request_id, "prepared")]
    _refused(computer, {"goal": GOAL}, "team_exists")
    assert computer.rows() == [(request_id, "prepared")] and _plans(computer) == []
    # Any entry that clears (here a plan reached directly) spares it: its team is committed.
    with pytest.raises(AccessDenied, match="^team_exists$"):
        team_start.plan_team(computer.access, GOAL)
    assert computer.rows() == [(request_id, "prepared")] and computer.state() == "team_added"
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}


@pytest.mark.parametrize("failing", ["_mark", "_start_waiter"])
def test_a_start_handed_to_the_updater_answers_team_starting(started, monkeypatch, failing):
    """Once dispatched the start happened: a lost mark, or a finish that could not start, is no refusal."""
    computer = started

    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("synthetic")
    monkeypatch.setattr(team_start if failing == "_mark" else guide, failing, fails)
    result = _run(computer, {"goal": GOAL})
    record = read_update(computer.case.installation)
    assert result == {"state": "team_starting", "request_id": record["request_id"]}
    assert computer.rows() == [(record["request_id"], "prepared" if failing == "_mark" else "dispatched")]
    assert computer.team() == {"state": "launching", "request_id": record["request_id"]}
    assert _plans(computer) == []


@pytest.mark.parametrize("where", ["card", "check_cancel", "start"])
def test_an_unexpected_error_before_the_start_clears_the_plan(started, monkeypatch, where):
    computer = started

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic")
    channel = Channel(during=boom if where == "card" else None)
    if where == "check_cancel":
        channel.check_cancel = boom
    elif where == "start":
        monkeypatch.setattr(team_start, "start_team", boom)
    with pytest.raises(RuntimeError, match="^synthetic$"):
        _run(computer, {"goal": GOAL}, channel)
    assert channel.cards == ["start_team"] and _plans(computer) == [] and computer.rows() == []


@pytest.mark.parametrize("state, refusal", [("fresh", "not_started"), ("starting", "not_started"),
                                            ("other", "use_full_guide")])
def test_a_computer_not_started_refuses_before_any_card(tmp_path, monkeypatch, state, refusal):
    """Not started, or one today's guide has state on (the run's own admission, before any intent)."""
    computer = Computer(tmp_path, monkeypatch)
    _linux(monkeypatch)
    if state == "starting":
        computer.run()
    elif state == "other":
        (computer.case.root / "state/config.json").write_text("{}")
    view = SimpleNamespace(computer=computer, access=computer.access)
    for intent in ({"goal": GOAL}, {}):
        _refused(view, intent, refusal)


def test_not_here_over_ssh(started):
    computer = started
    channel = Channel()
    with pytest.raises(StdioRefused, match="^not_here$"):
        guide._team_run(computer.computer.paths(), computer.access, computer.case.package(computer.computer.revision),
                        "started", {"goal": GOAL}, consent=StdioGuideConsent(channel), ssh=object())
    assert channel.cards == []


@pytest.mark.parametrize("change", ["settings", "project name taken"])
def test_after_the_yes_a_changed_plan_starts_nothing(started, change):
    """Changed while the card was open: refused after the yes, the plan cleared, no addition left."""
    refusal = "preview_lapsed"
    computer = started
    record = read_update(computer.case.installation)

    def change():
        if change == "settings":
            settings = computer.case.settings
            settings.write_text((settings.read_text() if settings.exists() else "") + "# changed\n")
        else:
            computer.take()
    channel = Channel(during=change)
    with pytest.raises(StdioRefused) as refused:
        _run(computer, {"goal": GOAL}, channel)
    assert refused.value.code == refusal and channel.cards == ["start_team"]
    assert _plans(computer) == [] and computer.rows() == [] and computer.waiters == []
    assert read_update(computer.case.installation) == record
    assert not (computer.root / "local/web-app").exists()
    assert computer.team() == {"state": "none"}


def test_the_card_answer_names_the_team_s_sender(started):
    """The name comes from the card's answer: a refused one starts nothing."""
    computer = started
    with pytest.raises(StdioRefused, match="^setup_denied$"):
        _run(computer, {"goal": GOAL}, Channel(answer="ada-lovelace"))
    assert computer.rows() == [] and _plans(computer) == []


def test_the_link_intent_and_the_team_intent_never_run_together(started):
    _refused(started, {"goal": GOAL}, "invalid_request", link_claude=True)
    assert _plans(started) == []


@pytest.mark.parametrize("intent", [None, True, "team", ["goal"]])
def test_anything_but_an_object_is_no_team_intent(started, intent):
    """As with the link intent: no team card is asked, and the run is today's."""
    from tests.test_owner_computer_run import lasting_service
    computer = started
    channel = Channel()
    with lasting_service(computer.computer):
        assert _run(computer, intent, channel)["state"] == "computer_ready"
    assert channel.cards == [] and _plans(computer) == []


# The finish fallback: the team intent with no goal, when the team runs and its goal was never sent.
def test_the_finish_card_sends_the_recorded_goal_once(started):
    computer = started
    request_id = _goal_unsent(computer)
    channel = Channel()
    assert _run(computer, {}, channel) == {"state": "team_running", "request_id": request_id}
    assert channel.cards == ["finish_team"]
    assert channel.scopes == [{"request_id": request_id, "fleet": "web-app", "goal": GOAL, "alias": ALIAS}]
    _sent_once(computer)
    assert computer.card.registered == [ALIAS]
    assert computer.team() == {"state": "running", "request_id": request_id, "goal": {"state": "sent"}}
    with sqlite3.connect(computer.access.path) as conn:
        payload = json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])
    assert payload["messages"]["by"] == "page"
    # Once it ran, the intent with no goal finds a running team.
    with pytest.raises(StdioRefused, match="^team_exists$"):
        _run(computer, {}, Channel())
    _sent_once(computer)


# A start with no goal: the team intent {} on a computer with no team. The lead asks the person what to work on.
def _no_goal_ids(computer, channel, result):
    record = read_update(computer.case.installation)
    return {"plan_id": channel.scopes[0]["plan_id"], "request_id": result["request_id"],
            "config_fingerprint": record["config_fingerprint"], "target": record["target"]}


def test_the_team_run_with_no_goal_starts_a_team_on_one_card_and_sends_nothing(started):
    """The same start_team card with goal null; the team file has no mission and the lead's
    first prompt asks the person what to work on; the finish registers the person and sends nothing,
    and the start reads running, never goal_unsent."""
    from claudlobby.commands.setup import OPENING_RULE, TEAM_KICKOFF
    import yaml
    computer = started
    channel = Channel()
    result = _run(computer, {}, channel)
    assert result["state"] == "team_starting" and channel.cards == ["start_team"]
    [scope] = channel.scopes
    assert set(scope) == CARD and scope["goal"] is None
    assert computer.team() == {"state": "launching", "request_id": result["request_id"]}
    team_file = yaml.safe_load((computer.root / "local/web-app/fleet.yaml").read_text())["fleet"]
    assert "mission" not in team_file
    lead = team_file["bots"]["lead"]
    assert lead["startup_prompt"].endswith(" " + TEAM_KICKOFF)
    assert OPENING_RULE in lead["tool_permissions"]["allow"]
    assert all(OPENING_RULE not in bot.get("tool_permissions", {}).get("allow", [])
               for name, bot in team_file["bots"].items() if name != "lead")
    computer.case.run_job()
    # Its finish has not run yet: the person and the team cannot message each other, and no goal waits.
    assert computer.team() == {"state": "unfinished", "request_id": result["request_id"]}
    from claudlobby import message_context
    with pytest.raises(message_context.OwnerNotReady):
        message_context.team_opening(computer.root, "web-app")
    ids = _no_goal_ids(computer, channel, result)
    done = computer.finish(ids, unattended=True)
    assert done["messages"]["state"] == "allowed" and done["messages"]["goal"] == {"state": "none"}
    assert computer.card.sent == [] and computer.card.registered == [ALIAS]
    assert computer.team() == {"state": "running", "request_id": result["request_id"], "goal": {"state": "none"}}
    # The lead's opening rests on the owner's own records: this start, its team and lead, its person.
    opening = message_context.team_opening(computer.root, "web-app")
    assert opening.start_request_id == result["request_id"] and opening.person.alias == ALIAS
    with sqlite3.connect(computer.access.path) as conn:
        finished = json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])["messages"]
    assert (opening.fleet_uid, opening.lead_uid, opening.person.uid) == (
        finished["fleet_uid"], finished["lead_uid"], finished["actor_uid"]) and opening.lead_uid is not None
    with pytest.raises(message_context.NotGoallessStart):
        message_context.team_opening(computer.root, "another-team")
    recorded = {"request_id": "00000000-0000-4000-8000-0000000000aa", "message_id": "msg_" + "a" * 32}
    team_start.record_opening(computer.access, result["request_id"], recorded)
    team_start.record_opening(computer.access, result["request_id"], recorded)  # the same again: no change
    with pytest.raises(AccessDenied, match="already_opened"):
        team_start.record_opening(computer.access, result["request_id"], {**recorded, "message_id": "msg_" + "b" * 32})
    with pytest.raises(message_context.AlreadyOpened):
        message_context.team_opening(computer.root, "web-app")
    # A second finish keeps the opening beside the start.
    computer.finish(ids, unattended=True)
    with pytest.raises(message_context.AlreadyOpened):
        message_context.team_opening(computer.root, "web-app")
    _refused(computer, {}, "team_exists")
    _refused(computer, {"goal": GOAL}, "team_exists")
    assert computer.card.sent == []


def test_a_start_with_no_goal_whose_finish_never_ran_is_finished_by_the_finish_card(started):
    """unfinished: the intent {} shows the finish card (goal null), and its yes finishes the start, sending nothing."""
    computer = started
    result = _run(computer, {})
    _refused(computer, {}, "busy")  # launching
    computer.case.run_job()
    assert computer.team() == {"state": "unfinished", "request_id": result["request_id"]}
    channel = Channel()
    assert _run(computer, {}, channel) == {"state": "team_running", "request_id": result["request_id"]}
    assert channel.cards == ["finish_team"]
    assert channel.scopes == [{"request_id": result["request_id"], "fleet": "web-app", "goal": None, "alias": ALIAS}]
    assert computer.card.sent == [] and computer.card.registered == [ALIAS]
    assert computer.team() == {"state": "running", "request_id": result["request_id"], "goal": {"state": "none"}}
    _refused(computer, {}, "team_exists")


@pytest.mark.parametrize("answer, refusal", [(False, "declined"), ("human:grace-hopper", "invalid_request")])
def test_a_finish_card_without_its_yes_sends_nothing(started, answer, refusal):
    computer = started
    request_id = _goal_unsent(computer)
    with pytest.raises(StdioRefused, match=f"^{refusal}$"):
        _run(computer, {}, Channel(decline=answer is False, answer=answer))
    assert computer.card.sent == [] and computer.card.registered == []
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}


def test_the_finish_is_refused_while_the_start_is_in_flight(started):
    """With no team the intent with no goal is a start (see the tests of a start with no goal)."""
    computer = started
    _run(computer, {"goal": GOAL})
    _refused(computer, {}, "busy")
    assert computer.card.sent == []


# A finish the person asks for also runs under a later update than the start's own.
def _payload(computer):
    with sqlite3.connect(computer.access.path) as conn:
        return json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])


def _written(computer, **changes):
    """Another update's record, written as ``_replace_record`` writes it."""
    path = computer.case.installation.data_root / "state" / "update.json"
    record = {**read_update(computer.case.installation), **changes}
    path.write_bytes(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
    return read_update(computer.case.installation)


def _refused_mission(computer, monkeypatch, *, blocked_by=None):
    """A real mission change the updater refuses: the team file changes just before it reads it again."""
    from claudlobby import git_update, mission_edit, mission_texts
    package = computer.case.package(git_update._head(computer.case.installation))
    source = computer.root / "local/web-app/fleet.yaml"
    declared, keep = source.read_bytes(), mission_texts.keep

    def then_edited(*args, **kwargs):
        keep(*args, **kwargs)
        source.write_bytes(declared + b"# a later edit\n")
    preview = mission_edit.preview_mission(package, "web-app", "Another mission", target="team")
    with monkeypatch.context() as patch:
        patch.setattr(mission_texts, "keep", then_edited)
        with pytest.raises(ValueError, match="previous update outcome unverified" if blocked_by else None):
            mission_edit.recompose_mission(package, "web-app", "Another mission", preview["request_id"],
                                           preview["review"], target="team")
    if blocked_by:
        assert source.read_bytes() == declared
        assert read_update(computer.case.installation) == blocked_by
        return blocked_by
    source.write_bytes(declared)
    record = read_update(computer.case.installation)
    assert record["request_id"] == preview["request_id"] and record["mission_refused"]
    assert record["stage_error"]["stage"] in {"render", "prepare"}  # as a real refusal leaves it
    return record


@pytest.mark.parametrize("later", ["update", "refused mission"])
def test_a_goal_is_sent_once_after_a_later_update(started, monkeypatch, later):
    """The message id and the lock are the start's own, never the later update's. The team file is not
    read for the goal again: it may have been made under words this version no longer writes."""
    from claudlobby.commands.host_owner_setup import _finish_path, goal_request_id
    computer = started
    request_id = _goal_unsent(computer)
    record = _replace_record(computer) if later == "update" else _refused_mission(computer, monkeypatch)
    assert record["request_id"] != request_id
    monkeypatch.setattr(team_start.StartCard, "check_frozen", lambda *_: pytest.fail("read the team file"))
    channel = Channel()
    assert _run(computer, {}, channel) == {"state": "team_running", "request_id": request_id}
    assert channel.scopes == [{"request_id": request_id, "fleet": "web-app", "goal": GOAL, "alias": ALIAS}]
    assert computer.card.sent == [(ALIAS, goal_request_id(request_id), GOAL)]
    assert _finish_path(computer.root, request_id, "lock").exists()
    assert not _finish_path(computer.root, record["request_id"], "lock").exists()
    assert computer.team() == {"state": "running", "request_id": request_id, "goal": {"state": "sent"}}
    _refused(computer, {}, "team_exists")
    _sent_once(computer)


def test_a_start_with_no_goal_is_finished_after_a_later_update_and_sends_nothing(started):
    computer = started
    request_id = _run(computer, {})["request_id"]
    computer.case.run_job()
    _replace_record(computer)
    assert computer.team() == {"state": "unfinished", "request_id": request_id}
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    assert computer.card.sent == [] and computer.card.registered == [ALIAS]
    assert computer.team() == {"state": "running", "request_id": request_id, "goal": {"state": "none"}}


@pytest.mark.parametrize("another_lead", [False, True])
def test_a_goal_sent_by_a_finish_that_then_stopped_is_not_sent_again_after_an_update(started, monkeypatch, another_lead):
    """The send happened and its record did not: the next finish finds the receipt, under any update, also
    when that update gave the team another lead: the goal went to the one recorded."""
    computer = started
    request_id = _goal_unsent(computer)
    keep = guide._keep

    def stops(store, card, value, **kwargs):
        if (value.get("goal") or {}).get("state") == "sent":
            raise KeyboardInterrupt
        return keep(store, card, value, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(guide, "_keep", stops)
        with pytest.raises(KeyboardInterrupt):
            _run(computer, {})
    _sent_once(computer)
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}
    _replace_record(computer)
    lead = _payload(computer)["messages"]["lead_uid"]
    if another_lead:
        register = computer.card.register
        monkeypatch.setattr(computer.card, "register", lambda *args: {**register(*args), "lead_uid": "actor_" + "9" * 32})
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    _sent_once(computer)
    assert computer.team()["goal"] == {"state": "sent"} and _payload(computer)["messages"]["lead_uid"] == lead


def test_a_goal_whose_outcome_is_unknown_is_never_sent_again(started, monkeypatch):
    computer = started
    _goal_unsent(computer)
    send = computer.card.send

    def uncertain(*args):
        send(*args)
        monkeypatch.setattr(computer.card, "receipt", lambda *_: (_ for _ in ()).throw(OSError("synthetic")))
    monkeypatch.setattr(computer.card, "send", uncertain)
    _run(computer, {})
    assert computer.team()["goal"]["state"] == "unknown"
    _replace_record(computer)
    _refused(computer, {}, "team_exists")
    _sent_once(computer)


@pytest.mark.parametrize("already", [False, True])
def test_an_update_just_before_the_send_keeps_the_goal_waiting(started, monkeypatch, already):
    """``already``: the finish itself runs under a later update. Nothing is sent, and the next run sends it."""
    computer = started
    request_id = _goal_unsent(computer)
    if already:
        _replace_record(computer)
    send = computer.card.send

    def updated(*args):
        _written(computer, request_id="00000000-0000-4000-8000-00000000000b", addition_scope=None)
        send(*args)
    with monkeypatch.context() as patch:
        patch.setattr(computer.card, "send", updated)
        with pytest.raises(StdioRefused, match="^goal_unsendable$"):
            _run(computer, {})
    assert computer.card.sent == [] and computer.team() == {"state": "goal_unsent", "request_id": request_id}
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    _sent_once(computer)


@pytest.mark.parametrize("when", ["before the card", "while it is open"])
@pytest.mark.parametrize("changed", ["binding_snapshot", "owner_revision"])
def test_a_changed_owner_or_link_refuses_and_saves_nothing(started, monkeypatch, changed, when):
    """No finish can take that start up again, so a project change no longer waits for it."""
    from tests.test_team_start import _edit_row
    computer = started
    installation = computer.case.installation
    request_id = _goal_unsent(computer)
    state = computer.team()
    assert team_start.finish_waits(computer.access, installation, state)
    value = _payload(computer)[changed]

    def change():
        if when == "before the card":
            _edit_row(computer, request_id, **{changed: value + 1 if changed == "owner_revision" else "other"})
        elif changed == "binding_snapshot":  # another website account bound, as its row would read
            with sqlite3.connect(computer.access.path) as conn:
                conn.execute("UPDATE workspace_bindings SET subject=?", ("00000000-0000-4000-8000-00000000000b",))
        else:  # paired again
            grant = computer.access._grant
            monkeypatch.setattr(type(computer.access), "_grant",
                                lambda self, conn: replace(grant(conn), revision=value + 1))
    if when == "before the card":
        change()
        _refused(computer, {}, "goal_unsendable")
    else:
        with pytest.raises(StdioRefused, match="^goal_unsendable$"):
            _run(computer, {}, Channel(during=change))
    assert "messages" not in _payload(computer)
    assert computer.card.sent == [] and computer.card.registered == []
    assert computer.team() == state and not team_start.finish_waits(computer.access, installation, state)


@pytest.mark.parametrize("wrong", ["unfinished", "unhealthy", "another revision", "another team file"])
def test_a_later_update_that_does_not_stand_refuses_and_keeps_the_goal_waiting(started, monkeypatch, wrong):
    computer = started
    request_id = _goal_unsent(computer)
    _replace_record(computer)
    if wrong == "unfinished":
        _written(computer, phase="quiesce")
    elif wrong == "unhealthy":
        _written(computer, health_errors={"lead": "synthetic"})
    elif wrong == "another revision":
        _written(computer, target="f" * 40)
    else:
        from claudlobby import active_config
        read = active_config.read_current_config

        def moved(root, **kwargs):
            snapshot = read(root, **kwargs)
            return {**snapshot, "fleets": {name: {**team, "manifest": team["manifest"] + ".other"}
                                           for name, team in snapshot["fleets"].items()}}
        monkeypatch.setattr(active_config, "read_current_config", moved)
    _refused(computer, {}, "goal_unsendable")
    assert computer.card.sent == [] and "messages" not in _payload(computer)
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}
    # Another team file is for good, so a project change stops waiting; the others end with the next update.
    waits = team_start.finish_waits(computer.access, computer.case.installation, computer.team())
    assert waits is (wrong != "another team file")


@pytest.mark.parametrize("when", ["just before the send", "between two runs"])
def test_a_lead_changed_by_an_update_gets_the_goal(started, monkeypatch, when):
    computer = started
    request_id = _goal_unsent(computer)
    card, send, new = computer.card, computer.card.send, "act_" + "9" * 32

    def another_lead(alias, sent_id, text, check):
        def checked(ctx, route):
            check(ctx, SimpleNamespace(peer=SimpleNamespace(uid=new)))
        send(alias, sent_id, text, checked)
        card.receipts[sent_id].recipient_uid = new

    def stops(*args):
        if when == "between two runs":
            raise OSError("synthetic: nothing was sent")
        change()
        another_lead(*args)

    def change():
        register = card.register
        _replace_record(computer)
        monkeypatch.setattr(card, "register", lambda *args: {**register(*args), "lead_uid": new})
        monkeypatch.setattr(card, "send", another_lead)
    monkeypatch.setattr(card, "send", stops)
    with pytest.raises(StdioRefused, match="^goal_unsendable$"):
        _run(computer, {})
    if when == "between two runs":
        change()
    assert card.sent == [] and computer.team() == {"state": "goal_unsent", "request_id": request_id}
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    _sent_once(computer)
    assert _payload(computer)["messages"]["lead_uid"] == new
    assert computer.team()["goal"] == {"state": "sent"}


def test_the_computers_own_finish_never_runs_under_a_later_update(started):
    from claudlobby.command_result import CommandFailure
    computer = started
    _goal_unsent(computer)
    ids = _last_ids(computer)
    _replace_record(computer)
    with pytest.raises(CommandFailure):
        computer.finish(ids, unattended=True)
    assert computer.card.sent == [] and computer.card.registered == []


def test_a_finish_that_finds_another_finish_running_refuses_busy(started):
    """Another finish took the start's lock after the card: nothing is sent twice, and the answer is busy."""
    computer = started
    request_id = _goal_unsent(computer)
    held = []

    def take():
        held.append(guide._finish_lock(computer.root, request_id))
        assert held[0].__enter__() is True
    try:
        with pytest.raises(StdioRefused, match="^busy$"):
            _run(computer, {}, Channel(during=take))
    finally:
        held[0].__exit__(None, None, None)
    assert computer.card.sent == []


def test_a_record_replaced_while_the_finish_card_was_open_sends_nothing(started):
    computer = started
    request_id = _goal_unsent(computer)
    with pytest.raises(StdioRefused, match="^goal_unsendable$"):
        _run(computer, {}, Channel(during=lambda: _replace_record(computer)))
    assert computer.card.sent == [] and computer.card.registered == []
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}
    # The next run finds that update done, and sends the goal.
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    _sent_once(computer)


def test_a_finish_carried_on_from_another_finisher_records_who_finished_it(started):
    """The computer's own finish wrote its record and died; the finish card carries it on."""
    from claudlobby.commands.host_owner_setup import _keep, goal_request_id
    computer = started
    request_id = _goal_unsent(computer)
    _keep(computer.access, team_start.recorded_start(computer.access, request_id),
          {"state": "in_progress", "by": "computer", "alias": ALIAS, "renamed": False,
           "goal": {"request_id": goal_request_id(request_id)}})
    assert computer.team() == {"state": "goal_unsent", "request_id": request_id}
    assert _run(computer, {}) == {"state": "team_running", "request_id": request_id}
    _sent_once(computer)
    with sqlite3.connect(computer.access.path) as conn:
        messages = json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])["messages"]
    assert (messages["state"], messages["by"], messages["finished_by"]) == ("allowed", "computer", "page")


def test_a_failed_start_refuses_the_finish_too(started, monkeypatch):
    computer = started
    _changed_and_cleared(computer, monkeypatch)
    _refused(computer, {}, "team_start_failed")


@pytest.mark.parametrize("goal", [{"goal": GOAL}, {}], ids=["with a goal", "with none"])
def test_a_start_that_left_a_changed_file_is_started_again(started, monkeypatch, goal):
    """``again`` passes over it: the card names the file, which stays, and a yes starts the team."""
    computer = started
    kept = _changed_and_cleared(computer, monkeypatch)
    channel = Channel()
    assert _run(computer, {**goal, "again": True}, channel)["state"] == "team_starting"
    assert channel.cards == ["start_team"] and channel.scopes[0]["kept_file"] == kept
    assert [state for _request, state in computer.rows()] == ["cleared", "dispatched"]
    computer.case.run_job()
    assert computer.fleets() == {"web-app"} and list((computer.root / "local/web-app").glob("fleet.yaml.set-aside-*"))


@pytest.mark.parametrize("goal", [GOAL, None], ids=["a goal to send", "no goal"])
def test_again_with_nothing_to_pass_over_still_finishes_a_start(started, goal):
    computer = started
    _run(computer, {} if goal is None else {"goal": goal}, Channel())
    computer.case.run_job()
    assert computer.team()["state"] == ("unfinished" if goal is None else "goal_unsent")
    channel = Channel()
    assert _run(computer, {"again": True}, channel)["state"] == "team_running" and channel.cards == ["finish_team"]


def test_a_no_to_starting_again_leaves_no_failed_start_behind(started, monkeypatch):
    computer = started
    kept = _changed_and_cleared(computer, monkeypatch)
    with pytest.raises(StdioRefused, match="^declined$"):
        _run(computer, {"goal": GOAL, "again": True}, Channel(decline=True))
    assert computer.team() == {"state": "none"}
    # Pressed as an ordinary start now; the card still says where the file is.
    channel = Channel()
    assert _run(computer, {"goal": GOAL}, channel)["state"] == "team_starting"
    assert channel.scopes[0]["kept_file"] == kept


def test_a_dispatched_addition_that_failed_refuses_team_start_failed(started, monkeypatch):
    """team_added from dispatch on, failed or not: the team intent says the start needs help, not team_exists."""
    computer = started
    _stopped(computer, monkeypatch, "after dispatch")
    record = read_update(computer.case.installation)
    failed = {**record, "phase": "done", "health_errors": {"lead": "synthetic"}}
    from claudlobby import git_update
    monkeypatch.setattr(git_update, "read_update", lambda installation: failed)
    assert computer.state() == "team_added" and computer.team()["state"] == "failed"
    for intent in ({"goal": GOAL}, {}, {"goal": GOAL, "again": True}):  # only a kept file is passed over
        _refused(computer, intent, "team_start_failed")


def test_the_worst_case_cards_fit_one_output_line(started):
    """The longest goal on the wire, 2000 astral code points (12 escaped bytes each), through the real
    channel: its start, then the start card (the whole card) and the finish card, each one printable
    ASCII line within the 32 KiB output line, and the goal read back word for word."""
    from claudlobby.commands.owner_stdio import OUTPUT_BYTES, OwnerStdio
    from tests.test_owner_stdio import read_frame, start, wire
    goal = "\U0001F600" * 2000
    plan = team_start.plan_team(started.access, goal)
    scopes = {"start_team": {**plan["card"], "plan_id": plan["plan_id"], "expires_at": plan["expires_at"]},
              "finish_team": {"request_id": "00000000-0000-4000-8000-00000000000a", "fleet": "web-app", "goal": goal,
                              "alias": "human:" + "a" * 40}}
    incoming, client = os.pipe()
    observer, outgoing = os.pipe()
    try:
        console = OwnerStdio(incoming, outgoing)
        console.hello()
        session = read_frame(observer)["session_id"]
        threading.Thread(target=os.write, daemon=True, args=(client, wire(
            start(session, update_record=None, start_team={"goal": goal})))).start()
        assert console.start(computer=True)["start_team"] == {"goal": goal}
        answers = []
        thread = threading.Thread(target=lambda: answers.extend(
            console.approve(action, scope, expires_at=plan["expires_at"]) for action, scope in scopes.items()))
        thread.start()
        for seq, (action, scope) in enumerate(scopes.items(), start=2):
            raw = bytearray()
            while not raw.endswith(b"\n"):
                raw.extend(os.read(observer, 1))
            assert len(raw) <= OUTPUT_BYTES and all(32 <= byte <= 126 for byte in raw[:-1]), (action, len(raw))
            proposal = json.loads(raw)
            assert proposal["proposal"]["action"] == action and proposal["proposal"]["scope"] == scope
            os.write(client, wire({"version": 1, "type": "decide", "seq": seq, "session_id": session,
                                   "proposal_id": proposal["proposal_id"], "digest": proposal["digest"],
                                   "approve": True, "actor_alias": ALIAS}))
        thread.join(5)
        assert answers == [ALIAS, ALIAS]
    finally:
        for fd in (incoming, client, observer, outgoing):
            os.close(fd)


def test_today_s_guide_still_answers_use_team_run(started, monkeypatch):
    """The stable answer of today's guide on a started computer, before and after the team run added a team."""
    from claudlobby.plane.owner_access import AccessDenied
    computer = started
    monkeypatch.setattr(OwnerSetup, "session", lambda self, reader: None)
    engine = SetupEngine(computer.access)
    request = ("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "0" * 64, "0" * 40)
    for state in ("started", "team_added"):
        assert computer.state() == state
        with pytest.raises(AccessDenied, match="^use_team_run$"):
            engine.preview(object(), request[0], GOAL)
        with pytest.raises(AccessDenied, match="^use_team_run$"):
            engine.launch(object(), *request)
        if state == "started":
            _run(computer, {"goal": GOAL})


# The computer run's answer intent: one team request answered from the workspace. The card and the
# recording are tests/test_team_answer.py's; here: the run's admission, its refusals and its one card.
PERMISSION = "perm_" + "0123456789abcdef" * 2


class FakePlan:
    """What ``team_answer.plan_answer`` hands the run: a card (None for a "Not yet") and its checks."""

    def __init__(self, decision, alias="human:ada-lovelace", merges=None):
        self.decision, self.alias, self.merges = decision, alias, merges
        self.card = {"permission_id": PERMISSION} if decision == "approve" else None
        self.expires_at = 4102444800.0
        self.stood = 0

    def no(self):
        self.said_no = FakePlan("decline", self.alias)
        return self.said_no

    def stands(self):
        self.stood += 1


def _answering(monkeypatch, plan, calls, recorded=None):
    from claudlobby.plane import team_answer

    def plan_answer(access, package, permission_id, decision, *, checked):
        calls.append(("plan", permission_id, decision))
        return plan

    def answer(access, package, given):
        calls.append(("answer", given.decision))
        return recorded or {"decision": given.decision, "notified": True}
    monkeypatch.setattr(team_answer, "plan_answer", plan_answer)
    monkeypatch.setattr(team_answer, "answer", answer)


def _answer_run(computer, intent, channel, **kwargs):
    computer.channel = channel
    return guide.run_computer(SimpleNamespace(update_record=None, answer=intent, **kwargs),
                              computer.computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                              profile=computer.computer.profile).data


def test_a_yes_shows_one_card_checks_it_again_and_records_the_answer(started, monkeypatch):
    calls, plan = [], FakePlan("approve")
    _answering(monkeypatch, plan, calls)
    channel = Channel(answer="human:ada-lovelace")
    data = _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, channel)
    assert data == {"state": "answered", "decision": "approve", "notified": True}
    assert channel.cards == ["answer_request"] and channel.scopes == [plan.card] and channel.expiries == [plan.expires_at]
    assert calls == [("plan", PERMISSION, "approve"), ("answer", "approve")] and plan.stood == 1


@pytest.mark.parametrize("ending", ["a yes", "a no with the name", "declined", "expired"])
def test_a_merges_pictures_stand_beside_its_card_and_end_with_it(started, monkeypatch, ending):
    from claudlobby import page_picture
    from claudlobby.commands.owner_stdio import Declined
    made, calls = [], []

    class Beside:
        def __init__(self, *given):
            made.append(given)
            self.is_closed = False

        def close(self):
            self.is_closed = True
    monkeypatch.setattr(page_picture, "Beside", Beside)
    plan = FakePlan("approve", merges=("a-repository", "c" * 40))
    _answering(monkeypatch, plan, calls)

    def ended():
        assert not channel.beside.is_closed
        if ending != "a yes":
            raise Declined("human:ada-lovelace") if ending == "a no with the name" else StdioRefused(ending)
    channel = Channel(answer="human:ada-lovelace", during=ended)
    intent = {"permission_id": PERMISSION, "decision": "approve", "pictures": True}
    if ending in ("declined", "expired"):
        with pytest.raises(StdioRefused, match=ending):
            _answer_run(started, intent, channel)
    else:
        assert _answer_run(started, intent, channel)["decision"] == ("approve" if ending == "a yes" else "decline")
    assert made == [(started.computer.paths().root, "a-repository", "c" * 40)]
    assert channel.scopes == [plan.card] and isinstance(channel.beside, Beside) and channel.beside.is_closed


def test_a_no_while_a_picture_is_being_taken_is_recorded_and_ends_the_taking(started, monkeypatch):
    from contextlib import nullcontext
    from claudlobby import page_picture
    taking, stopped = threading.Event(), threading.Event()

    def choose(_repository, _commit, _base, over):
        taking.set()
        if over.wait(30):
            stopped.set()
        raise page_picture.NoPicture("failed")
    monkeypatch.setattr(page_picture, "_turn", lambda *_: nullcontext())
    monkeypatch.setattr(page_picture, "choose", choose)

    def says_no():
        from claudlobby.commands.owner_stdio import Declined
        assert taking.wait(5) and not stopped.is_set()
        raise Declined("human:ada-lovelace")
    calls, channel = [], Channel(during=says_no)
    _answering(monkeypatch, FakePlan("approve", merges=("a-repository", "c" * 40)), calls)
    data = _answer_run(started, {"permission_id": PERMISSION, "decision": "approve", "pictures": True}, channel)
    assert data == {"state": "answered", "decision": "decline", "notified": True}
    assert calls == [("plan", PERMISSION, "approve"), ("answer", "decline")]
    assert stopped.wait(5), "nothing more is taken for a card that is gone"
    assert channel.beside.next() == {"commit": "c" * 40, "none": "taking"}


def test_a_page_that_asks_for_no_pictures_gets_none(started, monkeypatch):
    from claudlobby import page_picture
    monkeypatch.setattr(page_picture, "Beside", lambda *_: pytest.fail("taken for a page that would end its run"))
    _answering(monkeypatch, FakePlan("approve", merges=("a-repository", "c" * 40)), [])
    channel = Channel(answer="human:ada-lovelace")
    assert _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, channel)["state"] == "answered"
    assert channel.beside is None


def test_not_yet_shows_no_card_and_records_a_decline(started, monkeypatch):
    calls = []
    _answering(monkeypatch, FakePlan("decline"), calls, {"decision": "decline", "notified": False})
    channel = Channel()
    data = _answer_run(started, {"permission_id": PERMISSION, "decision": "decline"}, channel)
    assert data == {"state": "answered", "decision": "decline", "notified": False}
    assert channel.cards == [] and calls == [("plan", PERMISSION, "decline"), ("answer", "decline")]


@pytest.mark.parametrize("ending", ["declined", "expired", "cancelled"])
def test_no_yes_records_nothing(started, monkeypatch, ending):
    calls = []
    _answering(monkeypatch, FakePlan("approve"), calls)

    def ended():
        raise StdioRefused(ending)
    with pytest.raises(StdioRefused) as refused:
        _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, Channel(during=ended))
    assert refused.value.code == ending and calls == [("plan", PERMISSION, "approve")]


def _says_no(alias):
    from claudlobby.commands.owner_stdio import Declined

    def said():
        raise Declined(alias)
    return Channel(during=said)


def test_a_no_to_the_open_card_is_recorded_as_a_not_yet_in_the_same_run(started, monkeypatch):
    calls, plan = [], FakePlan("approve")
    _answering(monkeypatch, plan, calls)
    channel = _says_no("human:ada-lovelace")
    data = _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, channel)
    assert data == {"state": "answered", "decision": "decline", "notified": True}
    assert channel.cards == ["answer_request"] and calls == [("plan", PERMISSION, "approve"), ("answer", "decline")]
    assert (plan.stood, plan.said_no.stood) == (0, 1), "looked at once more, as what it is now"


def test_a_no_under_another_name_or_on_a_line_that_ends_records_nothing(started, monkeypatch):
    calls, asked = [], {"permission_id": PERMISSION, "decision": "approve"}
    _answering(monkeypatch, FakePlan("approve"), calls)
    with pytest.raises(StdioRefused, match="^invalid_request$"):
        _answer_run(started, asked, _says_no("human:someone-else"))
    channel = _says_no("human:ada-lovelace")

    def ended():
        raise StdioRefused("disconnected")
    channel.check_cancel = lambda: ended() if channel.cards else None
    with pytest.raises(StdioRefused, match="^disconnected$"):
        _answer_run(started, asked, channel)
    assert calls == [("plan", PERMISSION, "approve")] * 2


def test_a_yes_under_another_name_records_nothing(started, monkeypatch):
    calls = []
    _answering(monkeypatch, FakePlan("approve"), calls)
    with pytest.raises(StdioRefused, match="^invalid_request$"):
        _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, Channel(answer="human:someone-else"))
    assert calls == [("plan", PERMISSION, "approve")]


@pytest.mark.parametrize("code", ["no_team", "request_gone", "not_waiting", "no_alias", "request_unreadable",
                                  "branch_moved", "busy", "preview_lapsed"])
def test_a_refusal_of_the_plan_or_the_yes_is_the_runs_own_code(started, monkeypatch, code):
    from claudlobby.plane import team_answer
    from claudlobby.plane.owner_access import AccessDenied

    def refuse(*_args, **_kwargs):
        raise AccessDenied(code)
    monkeypatch.setattr(team_answer, "plan_answer", refuse)
    channel = Channel()
    with pytest.raises(StdioRefused) as refused:
        _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, channel)
    assert refused.value.code == code and channel.cards == []
    plan = FakePlan("approve")
    plan.stands = refuse
    monkeypatch.setattr(team_answer, "plan_answer", lambda *args, **kwargs: plan)
    with pytest.raises(StdioRefused) as refused:
        _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, Channel())
    assert refused.value.code == code


def test_the_answer_run_asks_the_operator_gate_before_anything(started, monkeypatch):
    from claudlobby.commands import operator_context
    from claudlobby.command_result import CommandFailure
    calls = []
    _answering(monkeypatch, FakePlan("approve"), calls)

    def gate(*_args, **_kwargs):
        raise CommandFailure("conflict", "operation requires an operator shell")
    monkeypatch.setattr(operator_context, "require_operator_context", gate)
    with pytest.raises(CommandFailure):
        _answer_run(started, {"permission_id": PERMISSION, "decision": "decline"}, Channel())
    assert calls == []


@pytest.mark.parametrize("state, refusal", [("fresh", "not_started"), ("starting", "not_started"),
                                            ("other", "use_full_guide")])
def test_an_answer_on_a_computer_not_started_refuses_before_any_card(tmp_path, monkeypatch, state, refusal):
    computer = Computer(tmp_path, monkeypatch)
    _linux(monkeypatch)
    if state == "starting":
        computer.run()
    elif state == "other":
        (computer.case.root / "state/config.json").write_text("{}")
    view = SimpleNamespace(computer=computer, access=computer.access)
    channel = Channel()
    with pytest.raises(StdioRefused, match=f"^{refusal}$"):
        _answer_run(view, {"permission_id": PERMISSION, "decision": "approve"}, channel)
    assert channel.cards == []


def test_an_answer_is_not_here_over_ssh_or_off_linux(started, monkeypatch):
    computer = started
    channel = Channel()
    with pytest.raises(StdioRefused, match="^not_here$"):
        guide._answer_run(computer.computer.paths(), computer.access,
                          computer.case.package(computer.computer.revision), "started",
                          {"permission_id": PERMISSION, "decision": "approve"},
                          consent=StdioGuideConsent(channel), ssh=object())
    assert channel.cards == []
    from claudlobby.plane import owner_setup
    monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    with pytest.raises(StdioRefused, match="^not_here$"):
        _answer_run(computer, {"permission_id": PERMISSION, "decision": "approve"}, channel)


def test_the_answer_intent_never_goes_with_another_intent(started):
    channel = Channel()
    for extra in ({"start_team": {}}, {"link_claude": True}):
        with pytest.raises(StdioRefused, match="^invalid_request$"):
            _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, channel, **extra)
    assert channel.cards == []


def test_an_answered_result_is_no_launch_hand_off(started):
    """R8: the computer's own finish starts only after a Launch's hand-off, never after an answer."""
    from claudlobby.commands.host_owner_setup import start_computer_finish
    assert start_computer_finish(started.computer.paths(), started.access,
                                 {"state": "answered", "decision": "approve", "notified": True}) is None
    assert started.waiters == []


def test_a_computer_that_cannot_make_the_project_refuses_after_the_yes_and_a_second_press_starts(started, monkeypatch):
    """git failing at the start: the run refuses project_unavailable, the plan is cleared and nothing is
    left but the cleared start's row; pressing Start team again plans a new card and starts the team."""
    from claudlobby import git_projects
    computer = started
    real = git_projects._run

    def no_git(*args, **kwargs):
        raise git_projects.ProjectGitError("unavailable", "git could not run on the shared repository")
    monkeypatch.setattr(git_projects, "_run", no_git)
    channel = Channel()
    with pytest.raises(StdioRefused) as refused:
        _run(computer, {"goal": GOAL}, channel)
    assert refused.value.code == "project_unavailable" and channel.cards == ["start_team"]
    assert _plans(computer) == [] and [state for _rid, state in computer.rows()] == ["cleared"] and computer.waiters == []
    assert not (computer.root / "local/web-app/fleet.yaml").exists() and computer.team() == {"state": "none"}
    monkeypatch.setattr(git_projects, "_run", real)
    assert _run(computer, {"goal": GOAL})["state"] == "team_starting"


# Intent-first: the team or answer intent as the first guide on a started computer, with no binding and no
# record. The computer checks what the page's status read and plain computer run did, before any card.
def _first(computer, channel, **intent):
    computer.channel = channel
    return guide.run_computer(SimpleNamespace(update_record=None, intent_first=True, **intent),
                              computer.computer.paths(), computer.access, consent=StdioGuideConsent(channel),
                              profile=computer.computer.profile).data


def _first_refused(computer, code, monkeypatch, intent=None):
    calls = []
    _answering(monkeypatch, FakePlan("approve"), calls)
    channel = Channel()
    with pytest.raises(StdioRefused) as refused:
        _first(computer, channel, **({"answer": {"permission_id": PERMISSION, "decision": "approve"}}
                                     if intent is None else intent))
    assert refused.value.code == code and channel.cards == [] and calls == []
    return refused.value


def test_intent_first_answers_on_a_started_computer(started, monkeypatch):
    from tests.test_owner_computer_run import lasting_service
    calls, plan = [], FakePlan("approve")
    _answering(monkeypatch, plan, calls)
    channel = Channel(answer="human:ada-lovelace")
    with lasting_service(started.computer) as requests:
        data = _first(started, channel, answer={"permission_id": PERMISSION, "decision": "approve"})
    assert data == {"state": "answered", "decision": "approve", "notified": True}
    assert channel.cards == ["answer_request"] and calls == [("plan", PERMISSION, "approve"), ("answer", "approve")]
    assert requests == [("/owner", "host.example.test")]  # the lasting service answered, as computer_ready reads it
    # "Not yet": no card, and the decline is recorded.
    calls.clear()
    _answering(monkeypatch, FakePlan("decline"), calls, {"decision": "decline", "notified": False})
    with lasting_service(started.computer):
        assert _first(started, Channel(), answer={"permission_id": PERMISSION, "decision": "decline"})["decision"] == "decline"


def test_intent_first_starts_a_team_on_one_card(started):
    from tests.test_owner_computer_run import lasting_service
    channel = Channel()
    with lasting_service(started.computer):
        data = _first(started, channel, start_team={"goal": GOAL})
    record = read_update(started.case.installation)
    assert data == {"state": "team_starting", "request_id": record["request_id"]} and channel.cards == ["start_team"]


@pytest.mark.parametrize("state", ["fresh", "starting"])
def test_intent_first_on_a_computer_not_started_is_not_started(tmp_path, monkeypatch, state):
    computer = Computer(tmp_path, monkeypatch)
    _linux(monkeypatch)
    if state == "starting":
        computer.run()
    view = SimpleNamespace(computer=computer, access=computer.access)
    for intent in ({"answer": {"permission_id": PERMISSION, "decision": "approve"}}, {"start_team": {"goal": GOAL}}):
        _first_refused(view, "not_started", monkeypatch, intent)


def test_intent_first_while_a_team_launch_is_under_way_is_use_full_guide(started, monkeypatch):
    """A record that is not a clean finish: the page's status read would not have run either."""
    _run(started, {"goal": GOAL})
    assert started.team()["state"] == "launching" and started.state() == "team_added"
    before = read_update(started.case.installation)
    _first_refused(started, "use_full_guide", monkeypatch)
    assert read_update(started.case.installation) == before


def test_intent_first_whose_service_does_not_answer_is_start_failed(started, monkeypatch):
    assert guide.INTENT_FIRST_READY_SECONDS <= 3 < guide.READY_SECONDS
    monkeypatch.setattr(guide, "INTENT_FIRST_READY_SECONDS", 0)
    refused = _first_refused(started, "start_failed", monkeypatch)
    assert refused.data["line"] == guide._NOT_READY
    _first_refused(started, "start_failed", monkeypatch, {"start_team": {"goal": GOAL}})
    assert _plans(started) == [] and started.rows() == []


def test_intent_first_not_here_off_linux(started, monkeypatch):
    from claudlobby.plane import owner_setup
    monkeypatch.setattr(owner_setup, "_linux", lambda: False)
    _first_refused(started, "not_here", monkeypatch)


@pytest.mark.parametrize("intent", [{}, {"link_claude": True}, {"start_team": {}, "answer": {}}])
def test_intent_first_takes_only_the_team_or_answer_intent(started, monkeypatch, intent):
    _first_refused(started, "invalid_request", monkeypatch, intent)


def test_intent_first_at_a_later_revision_is_admitted_by_the_record_on_disk(tmp_path, monkeypatch):
    """Moved by a finished update: the run with a binding must name the record; the intent-first run reads it."""
    from claudlobby.git_update import UpdateStore
    from tests.test_owner_computer_run import _moved, lasting_service
    computer = Computer(tmp_path, monkeypatch)
    _linux(monkeypatch)
    _request_id, later = _moved(computer)
    view = SimpleNamespace(computer=computer, access=computer.access)
    calls = []
    _answering(monkeypatch, FakePlan("decline"), calls, {"decision": "decline", "notified": False})
    intent = {"permission_id": PERMISSION, "decision": "decline"}
    with pytest.raises(StdioRefused, match="^installation_changed$"):
        _answer_run(view, intent, Channel())
    assert calls == []
    with lasting_service(computer):
        assert _first(view, Channel(), answer=intent) == {"state": "answered", "decision": "decline", "notified": False}
    # A record that is no clean finish admits nothing.
    with UpdateStore(computer.case.installation) as store:
        record = store.load()
        record["health_errors"] = {"claudlobby-plane-daemon.service": "unit failed to start"}
        store.save(record)
    calls.clear()
    with lasting_service(computer), pytest.raises(StdioRefused, match="^installation_changed$"):
        _first(view, Channel(), answer=intent)
    assert calls == [] and later == computer.revision


@pytest.mark.parametrize("updated", [False, True])
def test_a_refused_change_stops_no_run(started, monkeypatch, updated):
    """It changed nothing, so the computer is as its last clean update left it: also on a computer updated
    since it was prepared, where the record on disk is what admits the run."""
    computer = started
    request_id = _goal_unsent(computer)
    for _ in range(2):  # a second refused change replaces the first
        record = _refused_mission(computer, monkeypatch)
    if updated:
        computer.computer.profile.receipt_revision = computer.case.before
    monkeypatch.setattr(guide, "_computer_ready", lambda *_args, **_kwargs: None)

    def run(channel, **intent):
        return guide.run_computer(SimpleNamespace(**intent), computer.computer.paths(), computer.access,
                                  consent=StdioGuideConsent(channel), profile=computer.computer.profile).data
    named = [record["request_id"], record["target"]]
    with pytest.raises(StdioRefused, match="^already_linked$"):  # past every admission, to the link itself
        run(Channel(), update_record=named, link_claude=True)
    with pytest.raises(StdioRefused, match="^declined$"):
        run(Channel(decline=True), update_record=named, start_team={})
    assert run(Channel(), update_record=None, intent_first=True, start_team={}) == {
        "state": "team_running", "request_id": request_id}


@pytest.mark.parametrize("before", [
    {"stage_error": {"stage": "restore", "detail": "synthetic"}}, {"config_committed": False}, {"target": "before"},
    # A new change must not clear this earlier error by retiring the render.
    {"stage_error": {"stage": "retire-render", "detail": "synthetic"}}])
def test_a_refused_change_admits_no_computer_that_was_not_admitted_before_it(started, monkeypatch, before):
    from claudlobby.commands.owner_setup_consent import admitted_update
    computer = started
    _goal_unsent(computer)
    installed, receipt = computer.case.target, computer.case.before

    def refused(record):
        with pytest.raises(StdioRefused, match="^installation_changed$"):
            admitted_update(computer.case.installation, receipt, installed, [record["request_id"], record["target"]])
    clean = read_update(computer.case.installation)
    assert admitted_update(computer.case.installation, receipt, installed, [clean["request_id"], installed]) == clean
    prior = _written(computer, **({"target": receipt} if "target" in before else before))
    refused(prior)
    if "target" in before:  # that record's own update left no render of another revision behind
        shutil.rmtree(computer.case.installation.data_root / "state/update-work/render", ignore_errors=True)
    for _ in range(2):  # nor does a second one, over the first
        if "stage_error" in before:
            # The bound predecessor fails verification before a new request can be reserved.
            refused(_refused_mission(computer, monkeypatch, blocked_by=prior))
            continue
        record = _refused_mission(computer, monkeypatch)
        assert record["target"] == installed and record["settled_before"] is False
        refused(record)


@pytest.mark.parametrize("changes", [
    {"settled_before": False}, {"settled_before": None}, {"stage_error": {"stage": "restore", "detail": "synthetic"}},
    {"health_errors": {"lead": "synthetic"}}, {"mission_refused": False}])
def test_a_refused_change_is_settled_only_with_its_mark_and_no_error(started, monkeypatch, changes):
    from claudlobby.git_update import settled_update
    computer = started
    _goal_unsent(computer)
    record = _refused_mission(computer, monkeypatch)
    assert settled_update(record) and not settled_update(None)
    assert not settled_update({**record, **changes})
    # A record kept before the mark existed says nothing about the one it replaced.
    assert not settled_update({key: value for key, value in record.items() if key != "settled_before"})


def test_without_intent_first_the_runs_read_nothing_more(started, monkeypatch):
    """The full sequence is unchanged: its plain run already reached computer_ready."""
    def fail(*_args, **_kwargs):
        raise AssertionError("checked again")
    monkeypatch.setattr(guide, "_intent_first", fail)
    monkeypatch.setattr(guide, "_computer_ready", fail)
    calls = []
    _answering(monkeypatch, FakePlan("approve"), calls)
    data = _answer_run(started, {"permission_id": PERMISSION, "decision": "approve"}, Channel(answer="human:ada-lovelace"))
    assert data["state"] == "answered"
    assert _run(started, {"goal": GOAL})["state"] == "team_starting"
