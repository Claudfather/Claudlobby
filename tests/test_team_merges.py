"""A team that merges checked changes without asking, from the workspace: the card that lets it, the one that ends that
(claudlobby/plane/team_merges.py), the computer run's intent, and what the overview read tells of it.

The running team is that of tests/test_team_lead.py: Dee leads, Zoë changes files and Rhea reviews.
"""
from types import SimpleNamespace

import pytest

from claudlobby.active_config import resolve_active_context
from claudlobby.bot_left import left_rules
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.plane import team_answer, team_merges
from claudlobby.plane.mission_read import missions
from claudlobby.review_queries import checkers
from claudlobby.task_operations import TaskActor
from tests.test_bot_off import leaving
from tests.test_team_bot import TEAM, _rules
from tests.test_team_lead import leads  # noqa: F401
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_from_choices import made, made_before, went_on  # noqa: F401
from tests.test_team_projects import Channel
from tests.test_team_run_choices import computer  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401


@pytest.fixture
def merges(leads, monkeypatch):  # noqa: F811
    return merging(leads, monkeypatch)


def merging(leads, monkeypatch):  # noqa: F811
    """``merges(do)`` is the website's run; ``merges.on()`` whose yes lets the team merge now."""
    home = leads.computer
    # This start kept no name for the person: tests/test_team_answer.py has where it comes from.
    monkeypatch.setattr(team_answer, "_aliases", lambda *_: ({TEAM: "human:owner"}, {TEAM}))
    monkeypatch.setattr(team_answer, "_context", lambda _root, _package, _fleet, alias: SimpleNamespace(
        caller=TaskActor("actor_" + "3" * 32, alias)))

    def run(do="allow", *, fleet=leads.team, state=None, ssh=None, during=None, decline=False):
        run.channel = Channel(during=during, decline=decline)
        asked, consent = {"fleet": fleet, "do": do}, StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._merges_run(home.computer.paths(), home.access, home.case.native.package, state or "started", asked,
                                     consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, checked_merges=asked), home.computer.paths(), home.access,
                                  consent=consent, profile=home.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        before = run.on()
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)
        assert run.on() == before

    run.refuses, run.access, run.leads = refuses, home.access, leads
    run.on = lambda: [grant.actor_alias for grant in home.access.local_action_status().merge_grants]
    return run


def test_a_person_lets_a_team_merge_and_has_it_ask_again(merges):
    assert merges.on() == [] and missions(merges.access.root, merges.leads.installation)[TEAM]["checkers"] == ["rhea"]
    before = merges.leads.file.read_bytes()
    assert merges() == {"state": "merges_allowed", "fleet": TEAM}
    (card,) = merges.channel.scopes
    names = {"teams": {TEAM: "Online store"}, "bots": {f"{TEAM}/dee": "Dee", f"{TEAM}/rhea": "Rhea"}}
    assert merges.channel.cards == ["allow_checked_merges"]
    assert card == {"fleet": TEAM, "expires_at": card["expires_at"], "lead": "dee", "checkers": ["rhea"],
                    "projects": card["projects"], "names": names}
    assert merges.channel.expiries == [card["expires_at"]]
    (grant,) = merges.access.local_action_status().merge_grants
    assert grant.actor_alias == "human:owner" and team_merges.merging(merges.access.root) == {grant.fleet_uid}
    merges.refuses("already_set")

    assert merges("ask") == {"state": "merges_ask", "fleet": TEAM}
    (card,) = merges.channel.scopes
    assert merges.channel.cards == ["ask_before_merges"]
    assert card == {"fleet": TEAM, "expires_at": card["expires_at"], "names": {"teams": {TEAM: "Online store"}, "bots": {}}}
    assert merges.on() == [] == sorted(team_merges.merging(merges.access.root))
    merges.refuses("already_set", "ask")
    assert merges.leads.file.read_bytes() == before, "nothing of the team changes, so nothing restarts"


def test_declining_the_card_changes_nothing(merges):
    merges.refuses("declined", cards=1, decline=True)
    assert merges.on() == [] and merges.channel.cards == ["allow_checked_merges"]


def test_what_is_refused_before_the_card(merges, monkeypatch):
    merges.refuses("no_team", fleet="shop")
    merges.refuses("not_here", ssh=object())
    merges.refuses("not_started", state="prepared")
    with monkeypatch.context() as patch:
        patch.setattr(team_answer, "_aliases", lambda *_: ({}, {}))
        merges.refuses("no_alias")
    with monkeypatch.context() as patch:
        real = team_merges.crew
        patch.setattr(team_merges, "crew", lambda fleet: {**real(fleet), "checkers": []})
        merges.refuses("no_checker")


def test_what_changed_while_the_card_was_open(merges):
    owner = merges.access.current_grant()

    def again():
        merges.access.revoke_owner(expected_revision=merges.access.current_grant().revision)
    merges()
    (grant,) = merges.access.local_action_status().merge_grants

    def ended():
        merges.access.revoke_checked_merges(expected_owner=owner, fleet_uid=grant.fleet_uid)
        merges.access.allow_checked_merges(expected_owner=owner, fleet_uid=grant.fleet_uid, actor_uid=grant.actor_uid,
                                           actor_alias=grant.actor_alias)
    # The yes was to end another grant than the one that stands now.
    with pytest.raises(StdioRefused, match="preview_lapsed"):
        merges("ask", during=ended)
    assert merges.on() == [grant.actor_alias]
    merges("ask")
    with pytest.raises(StdioRefused, match="preview_lapsed"):
        merges(during=again)
    assert merges.on() == []


def test_another_workspace_lapses_the_card(merges, monkeypatch):
    def moved():
        monkeypatch.setattr(team_answer, "_owner", lambda access: "another workspace")
    with pytest.raises(StdioRefused, match="preview_lapsed"):
        merges(during=moved)
    assert merges.on() == []


def test_a_team_file_that_changed_lapses_the_card(merges, monkeypatch):
    def stale():
        from claudlobby.command_result import CommandFailure

        def check(*_args, **_how):
            raise CommandFailure("conflict", "changed")
        monkeypatch.setattr(type(merges.stamp), "check", check)
    from claudlobby.active_config import runtime_read_stamp
    merges.stamp = runtime_read_stamp(merges.access.root, package=merges.leads.computer.case.native.package)
    merges.refuses("preview_lapsed", cards=1, during=stale)


def test_the_only_bot_that_checks_leaves_while_the_team_merges_without_asking(computer, monkeypatch):  # noqa: F811
    """The card, the overview, the grant and the merge itself then say the same: allowed, and nobody checks."""
    off = leaving(computer, monkeypatch)
    merges, package, before = merging(off, monkeypatch), computer.case.native.package, _rules(off, "dee")[1]
    merges()
    (grant,) = merges.access.local_action_status().merge_grants
    off("rhea")
    assert off.channel.scopes[0]["nobody_checks"] is True and off.told()["checkers"] == ["rhea"]
    off.work()
    assert (off.told()["off_change"]["state"], off.told()["checkers"]) == ("done", [])
    fleet = resolve_active_context(root=merges.access.root, fleet=TEAM, package=package).fleet
    assert team_merges.crew(fleet)["checkers"] == [] == sorted(checkers({bot: it.role for bot, it in fleet.bots.items()}))
    # What the person allowed stands as it was, can be ended, and isn't allowed anew.
    assert merges.access.local_action_status().merge_grants == (grant,)
    assert team_merges.merging(merges.access.root) == {grant.fleet_uid}
    merges.refuses("already_set")
    assert merges("ask") == {"state": "merges_ask", "fleet": TEAM}
    merges.refuses("no_checker")
    # The lead keeps the rules about merging and about the records, and has those about what the bot left behind.
    after = _rules(off, "dee")[1]
    assert {"Bash(claudlobby plane emit*)", *left_rules(merges.access.root)} <= set(after)
    assert all("/rhea/" in rule for rule in set(before) - set(after)) and set(after) <= set(before)


def test_the_bot_that_checks_leaves_while_the_card_that_names_it_is_open(computer, monkeypatch):  # noqa: F811
    off = leaving(computer, monkeypatch)
    merges = merging(off, monkeypatch)
    merges.refuses("preview_lapsed", cards=1, during=lambda: (off("rhea"), off.work()))
    assert merges.channel.scopes[0]["checkers"] == ["rhea"] and merges.on() == []


def test_a_team_checks_beside_its_lead(made):  # noqa: F811
    from tests.test_team_from_choices import _choices, _marks
    marks = _marks("online-store")
    _, fleet, _ = made(_choices(marks, team="online-store"))
    found = team_merges.crew(fleet)
    (checker,) = found["checkers"]
    assert found["lead"] == fleet.manager != checker
    assert found["projects"] == sorted(project.name for project in fleet.bots[fleet.manager].projects) != []
    # Where the one that checks leads, nobody beside the lead does.
    _, fleet, _ = made(_choices(marks, team="online-store", lead=int(checker[3:])))
    assert (team_merges.crew(fleet)["lead"], team_merges.crew(fleet)["checkers"]) == (checker, [])


@pytest.mark.parametrize("value,good", [
    ({"fleet": "shop", "do": "allow"}, True), ({"fleet": "shop", "do": "ask"}, True), ({"fleet": "shop", "do": "yes"}, False),
    ({"fleet": "shop"}, False), ({"fleet": "no shop", "do": "ask"}, False), ({"fleet": "shop", "do": "ask", "bot": "x"}, False),
    ({"fleet": "shop", "do": ["ask"]}, False), (True, False), (None, False)])
def test_the_start_carries_exactly_a_team_and_what_to_do(value, good):
    assert owner_stdio._merges_intent(value) is good
