"""The first other bot of one that works alone and changes files, or gives advice: a bot that is made to lead, and that runs
the team from then on (claudlobby/bot_edit.py, claudlobby/plane/team_bot.py, ``OneMore.grown`` in
claudlobby/team_from_choices.py). And one that is made to lead and works alone takes any bot, as a chief of staff does.

``ivo``, ``sol`` and ``dee`` are ``join`` of tests/test_team_bot.py for a team of that one bot.
"""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import bot_edit, git_projects, git_update, lead_edit, projects_edit, team_from_choices
from claudlobby import update_operation as operation
from claudlobby.bot_left import left_rules
from claudlobby.commands.setup import OPENING_RULE
from claudlobby.composer import WORKER_SUDO_DENY
from claudlobby.git_update import MissionConflict, UpdateError, apply_or_continue, read_update
from claudlobby.plane import team_bot, team_lead, team_projects
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.planned_restart import first_lead, worked_alone
from claudlobby.team_add import TeamAddRefused
from claudlobby.team_choices import LEADS, takes_bot
from claudlobby.team_from_choices import as_made, one_more
from tests.test_add_team_or_bot import _after, _Killed, _native, _publication
from tests.test_projects_edit import from_git_checkouts
from tests.test_task_operations import estate  # noqa: F401
from tests.test_team_answer import tmp_path  # noqa: F401
from tests.test_team_bot import GIVES, _kept, _known, _nothing_of, joining
from tests.test_team_bot import _rules as rules_on_disk
from tests.test_team_from_choices import CAST, SEATS, _choices, _rules, but_for, made, made_before  # noqa: F401
from tests.test_team_grows import SHARES, STEP, _about, _up, _whole
from tests.test_team_lead import _decide, _sends_meanwhile, team  # noqa: F401
from tests.test_team_run_choices import bot, choices, computer  # noqa: F401

IVO = {"name": "Tea shop", "lead": None, "bots": [bot("b1", "cast.ivo", "Ivo")], "projects": ["shop"]}
SOL = {"name": "Tea shop", "lead": None, "bots": [bot("b1", "cast.sol", "Sol")]}
DEE = {"name": "Tea shop", "lead": None, "bots": [bot("b1", "cast.dee", "Dee")]}
TEAM, CHECKIN = "tea-shop", "com.claudlobby.tea-shop.manager-checkin"

WORK, MERGES, TELEGRAM = (line for line, _ in bot_edit._LED_LESS)
READS, WRITES_TO_OTHERS, PLANS = bot_edit.READS_PROJECT, bot_edit._WRITES_TO_OTHERS[0], bot_edit._PLANS[0]
RAISES = team_from_choices.MAY_RAISE
MERGE = "Bash(claudlobby --json project merge *)"


@pytest.fixture
def ivo(computer, monkeypatch):  # noqa: F811
    return _alone(computer, monkeypatch, IVO)


@pytest.fixture
def sol(computer, monkeypatch):  # noqa: F811
    return _alone(computer, monkeypatch, SOL)


@pytest.fixture
def dee(computer, monkeypatch):  # noqa: F811
    return _alone(computer, monkeypatch, DEE)


def _alone(computer, monkeypatch, start):  # noqa: F811
    """``join``, and in ``lines`` what a bot is told once the change is through."""
    join = joining(computer, monkeypatch, TEAM, **start)
    join.lines = []
    monkeypatch.setattr(operation, "_notify_lead", lambda context, _package, words, _request, event="team_restarted":
                        join.lines.append((context.fleet.manager, words)))
    return join


def _runs_it(join):
    """The bot that runs the team, by its file, the published configuration and the registry."""
    config = join.config()
    known = config["identities"]["fleets"][TEAM]
    assert known["manager_uid"] == known["bots"][known["manager"]] and _known(join, known["manager"])
    file = yaml.safe_load(join.file.read_bytes())["fleet"]
    assert file["manager"] == known["manager"] == yaml.safe_load(config["fleets"][TEAM]["fleet"])["fleet"]["manager"]
    return file["manager"]


def _number(join, name):
    return join.config()["identities"]["fleets"][TEAM]["bots"][name]


def _same_team(join, start, name, mark):
    """Whether the file is that of the same team, made with that bot as its lead from the start. Only the order inside a
    project's rules is left open: a team made anew lists them another way."""
    whole = _whole(join, {**start, "lead": "b9"}, name, mark)
    return yaml.safe_load(join.file.read_bytes()) == yaml.safe_load(whole)


# --- what changes hands -----------------------------------------------------------------------------


def _read(home, rules, conf=b"A=1\n", **more):
    allow, deny = rules
    return {home / bot_edit.SETTINGS: json.dumps({"permissions": {"allow": sorted(allow), "deny": sorted(deny)}, **more}).encode(),
            home / "bot.conf": conf}.__getitem__


def test_the_bots_that_are_made_to_lead_are_the_ones_with_that_role():
    assert LEADS == {mark for mark, seat in SEATS.items() if seat.place.role == "lead"} and len(LEADS) == 6


@pytest.mark.parametrize("mark", [mark for mark in CAST if mark not in {"cast.max", "cast.dee"}])
def test_every_bot_that_works_alone_can_be_led_and_each_rule_that_changes_is_on_the_card(made, mark):  # noqa: F811
    """The file is that of the same team made with this lead, and what the first one gives up is told line for line."""
    one, was, paths = made(_choices([mark]))
    home, folder, projects = paths.bot_runtime("pat0"), paths.bot_runtime("pat1"), Path.home().resolve() / "claudfather-projects"
    assert takes_bot(yaml.safe_load(one.content)["fleet"]) == "needs_lead"
    for lead in sorted(LEADS):
        whole, now, _ = made(_choices([mark, lead], lead=1))
        new = one_more({"from": lead, "name": "Pat1", "voice": None, "model": "sonnet", "job": ""}, made.package)
        file = new.grown(one.content, "pat1", whole.names.project, made.package, projects, True)
        assert yaml.safe_load(file) == yaml.safe_load(whole.content), lead
        assert as_made(made.folder / "fleet.yaml", file, paths, made.package, projects), lead
        before, after = _rules(was.bots["pat0"], was, paths), _rules(now.bots["pat0"], now, paths)
        kept = frozenset(git_projects.deny_rules(now.bots["pat0"].projects, lead=False))
        builds = SEATS[mark].place.role == "engineer"
        assert bot_edit._handed_over(_read(home, before), _read(home, after), home, "pat1", folder, kept) == (
            [*([] if builds else [READS]), WRITES_TO_OTHERS, PLANS], [WORK, *([MERGES] if builds else []), TELEGRAM]), lead
        # Every rule of the longest line is one that this bot loses, and the greeting is all that goes without a line.
        lost = before[0] - after[0]
        assert bot_edit._LED_LESS[0][1] <= lost and OPENING_RULE in lost and (MERGE in lost) is builds


def test_a_bot_that_an_earlier_version_made_gets_its_first_colleague(made):  # noqa: F811
    """It was told to leave the apostrophe of a name out. The file is that of the team made today with this lead."""
    whole = _choices(["cast.ivo", "cast.dee"], name="Zoë's shop", lead=1)
    whole["bots"][0]["name"], whole["bots"][1]["name"] = "Ivo O'Hara Jr.", "Dée"
    today, _, paths = made(whole)
    before, projects = made_before(made, "builder"), Path.home().resolve() / "claudfather-projects"
    assert takes_bot(yaml.safe_load(before)["fleet"]) == "needs_lead"
    joins = {key: value for key, value in whole["bots"][1].items() if key != "id"}
    file = one_more(joins, made.package).grown(before, "dee", today.names.project, made.package, projects, True)
    assert yaml.safe_load(but_for("mcp", file)) == yaml.safe_load(but_for("connectors", today.content))
    assert as_made(made.folder / "fleet.yaml", file, paths, made.package, projects)


CONF = b"BOOT_PRIORITY=1\nexport MANAGER_TMUX=a\nexport MANAGER_TMUX_SOCKET=b\n"


@pytest.mark.parametrize("what,said", [
    ({}, ([], [])), ({"shut": [MERGE]}, ([], [MERGES])), ({"shut": [OPENING_RULE]}, ([], [])),
    ({"shut": ["Skill(status)"]}, ([], [WORK])), ({"allow": ["Read(./projects/**)"]}, ([READS], [])),
    ({"open": ["CronCreate"]}, ([PLANS], [])), ({"deny": ["Bash(git *hooksPath*)"]}, ([], [])), ({"conf": CONF}, ([], [])),
    # One of the rules that it gives up, given to it; the greeting too.
    ({"allow": ["Bash(claudlobby --json task assign *)"]}, None), ({"allow": [OPENING_RULE]}, None), ({"allow": [MERGE]}, None),
    # A rule that only looks like one of a line, and those that no line is about.
    ({"shut": ["Bash(claudlobby --json task *)"]}, None), ({"allow": ["Bash(gh *)"]}, None), ({"shut": ["Read(./**)"]}, None),
    ({"open": ["WebSearch"]}, None), ({"open": [min(WORKER_SUDO_DENY)]}, None), ({"deny": ["Bash(gh *)"]}, None),
    ({"conf": b"MORE=1\n"}, None), ({"hooks": {}}, None), ({"folder": "another"}, None)])
def test_a_rule_that_no_line_is_about_refuses(tmp_path, what, said):  # noqa: F811
    kept, folder = frozenset(git_projects.deny_rules((), lead=False)), f"{tmp_path}/dee"
    allow = {"Read(./**)", MERGE, OPENING_RULE, "Skill(status)", "Bash(claudlobby --json task *)"}
    deny = {"CronCreate", "WebSearch", *WORKER_SUDO_DENY}
    after = ((allow - {*what.get("shut", ())}) | {*what.get("allow", ())},
             (deny - {*what.get("open", ())}) | {*what.get("deny", ()), *bot_edit._shut(what.get("folder", folder))})
    if "allow" in what:  # new to it
        allow = allow - {*what["allow"]}

    def handed():
        return bot_edit._handed_over(_read(tmp_path, (allow, deny)), _read(
            tmp_path, after, b"A=1\n" + what.get("conf", b""), **{key: what[key] for key in ("hooks",) if key in what}),
            tmp_path, "dee", folder, kept)
    if said is not None:
        assert handed() == said
    else:
        with pytest.raises(TeamAddRefused) as refused:
            handed()
        assert refused.value.code == "permissions"


def test_the_longest_line_names_its_rules_one_by_one():
    rules = bot_edit._LED_LESS[0][1]
    assert len(rules) == 32 and not any(rules & known for _, known in (*bot_edit._LED_MORE, *bot_edit._LED_FREED, *bot_edit._LED_LESS[1:]))


@pytest.mark.parametrize("what", [None, *GIVES])
def test_a_bot_alone_that_was_given_more_by_hand_is_not_as_made(made, what):  # noqa: F811
    one, _, paths = made(_choices(["cast.ivo"]))
    projects = Path.home().resolve() / "claudfather-projects"
    team = yaml.safe_load(one.content)
    team["fleet"]["defaults"].setdefault("tool_permissions", {}).setdefault("allow", [])
    team["fleet"].setdefault("plugins", {})
    if what is not None:
        GIVES[what](team["fleet"])
    file = _dee(made).grown(yaml.safe_dump(team, sort_keys=False, allow_unicode=True).encode(), "dee", "shop", made.package,
                            projects, True)
    assert as_made(made.folder / "fleet.yaml", file, paths, made.package, projects) is (what is None)


def _dee(made):  # noqa: F811
    return one_more({"from": "cast.dee", "name": "Dee", "voice": None, "model": "sonnet", "job": ""}, made.package)


# --- a running team ---------------------------------------------------------------------------------


def test_a_bot_that_works_alone_gets_a_lead_on_one_card(ivo):
    was, rules, uid = _kept(ivo), rules_on_disk(ivo, "ivo"), _number(ivo, "ivo")
    assert (ivo.told()["takes_bot"], ivo.told()["takes_lead"], _runs_it(ivo)) == ("needs_lead", "one_bot", "ivo")
    data = ivo("Dee", "cast.dee")
    (card,) = ivo.channel.scopes
    assert ivo.channel.cards == ["add_bot"] and card.keys() == {*team_bot.CARD_KEYS, "names"}
    assert [(row["bot"], row["step"]) for row in card["bots"]] == [("ivo", "none")]
    assert (card["bot"]["name"], card["bot"]["from"], card["bot"]["does"]) == ("dee", "cast.dee", "looks")
    assert _about(card) == {
        "lead": "dee", "leads": SHARES, "project": None,
        "others": [{"bot": "ivo", "can": [WRITES_TO_OTHERS, PLANS], "no_longer": [WORK, MERGES, TELEGRAM]}],
        "can": ["Run commands on this computer under your account.", "Look things up on the web.",
                "Write to the others and hand work on.", RAISES], "nobody_checks": True, "nobody_changes": False}
    assert "adding work to your project" in card["asks_first"]
    assert card["names"] == {"teams": {TEAM: "Tea shop"}, "bots": {f"{TEAM}/ivo": "Ivo"}}
    edit = read_update(ivo.installation)["mission_edit"]
    assert {key: edit[key] for key in ("kind", "name", "grows", "was", "was_uid")} == {
        "kind": "bot", "name": "dee", "grows": True, "was": "ivo", "was_uid": uid}

    # Until the updater has it nothing of the new bot is there, and nothing else can begin.
    change = {"request_id": card["request_id"], "bot": "dee", "name": "Dee", "project": None, "busy": []}
    assert data == {"state": "bot_joining", "request_id": card["request_id"]}
    assert ivo.told()["bot_change"] == {**change, "state": "changing"} and _nothing_of(ivo, "dee") and _runs_it(ivo) == "ivo"
    ivo.refuses("busy", "Kit", "cast.dee")
    done = ivo.work()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and ivo.told()["bot_change"] == {**change, "state": "done"}
    assert _same_team(ivo, IVO, "Dee", "cast.dee") and _runs_it(ivo) == "dee" and _number(ivo, "ivo") == uid
    assert _up(ivo, "ivo", "dee") and sum(CHECKIN in unit for unit in ivo.computer.case.native.states) == 1

    # Of the first bot only what goes with another lead changed, and its place in the computer's start order.
    now = _kept(ivo)
    assert {file for name, file in was if was[name, file] != now.get((name, file))} <= {
        *bot_edit.LED_FILES, "com.claudlobby.tea-shop.ivo.service", "com.claudlobby.tea-shop.ivo.plist"}
    allow, deny = rules_on_disk(ivo, "ivo")
    assert MERGE in rules[0] and MERGE not in allow and MERGE in rules_on_disk(ivo, "dee")[0]
    assert "Edit(./projects/**)" in allow and set(WORKER_SUDO_DENY) <= set(deny)
    assert set(left_rules(ivo.computer.root)) <= set(rules[1]) & set(deny)  # so these two are no difference
    # What each of the two reads first. The new one greets nobody: its first words list the answer that it gets.
    assert [name for name, _ in ivo.lines] == ["dee", "ivo"] and ivo.lines[1][1] == worked_alone("dee")
    assert ivo.lines[0][1].startswith(first_lead("ivo", {"all": 0, "lead": 0, "was": 0}) + " Your team restarted for ")
    assert "not_a_goalless_start" in (ivo.folder / "dee/bot.conf").read_text()

    # From then on it is a team like any other.
    assert (ivo.told()["takes_bot"], ivo.told()["takes_lead"]) == ("yes", "yes")
    ivo.lines.clear()
    ivo("Rhea", "cast.rhea")
    (card,) = ivo.channel.scopes
    assert (card["lead"], card["leads"], card["others"]) == ("dee", [], [{"bot": "dee", "can": STEP, "no_longer": []}])
    assert ivo.work()["phase"] == "done" and _up(ivo, "ivo", "dee", "rhea") and _runs_it(ivo) == "dee"
    assert [name for name, _ in ivo.lines] == ["dee"] and "You run this team now" not in ivo.lines[0][1]


def test_a_lead_joins_whatever_the_modes_of_the_two_checkouts(ivo, tmp_path, monkeypatch):  # noqa: F811
    """As for one more bot (tests/test_team_bot.py). Here a timed job begins with it, and the first bot's skills change."""
    case = ivo.computer.case
    _, outcomes = from_git_checkouts(case, case.native.package, tmp_path / "checkouts", monkeypatch, bot_edit)
    ivo("Dee", "cast.dee")
    done = ivo.work()
    assert outcomes and not any(outcomes)
    assert (done["phase"], done["health_errors"]) == ("done", {}) and _runs_it(ivo) == "dee"


def test_one_that_gives_advice_gets_a_lead_and_its_first_project(sol):
    assert sol("Dee", "cast.dee")["state"] == "bot_joining"
    (card,) = sol.channel.scopes
    assert _about(card) == {
        "lead": "dee", "leads": [SHARES[0], *SHARES[2:]],  # nobody changes files, so nobody asks before a change
        "project": {"name": TEAM, "origin": {"local": f"~/claudfather-projects/{TEAM}.git"}},
        "others": [{"bot": "sol", "can": [READS, WRITES_TO_OTHERS, PLANS], "no_longer": [WORK, TELEGRAM]}],
        "can": ["Run commands on this computer under your account.", "Look things up on the web.",
                "Write to the others and hand work on.", RAISES], "nobody_checks": True, "nobody_changes": True}
    done = sol.work()
    assert (done["phase"], done["health_errors"], _runs_it(sol)) == ("done", {}, "dee")
    assert git_projects.is_fresh_project(team_projects.project_path(TEAM), TEAM) and sol.told()["bot_change"]["project"] == TEAM
    assert _up(sol, "sol", "dee") and "Read(./projects/**)" in rules_on_disk(sol, "sol")[0]


def test_one_that_is_made_to_lead_and_works_alone_takes_any_bot(dee):
    assert dee.told()["takes_bot"] == "yes" and dee("Ivo", "cast.ivo", project="shop")["state"] == "bot_joining"
    (card,) = dee.channel.scopes
    assert (card["lead"], card["leads"], card["project"]["name"]) == ("dee", SHARES, "shop")
    (other,) = card["others"]
    assert (other["bot"], other["no_longer"]) == ("dee", []) and {WRITES_TO_OTHERS, PLANS, RAISES, *STEP} <= set(other["can"])
    assert RAISES not in card["can"] and "was" not in read_update(dee.installation)["mission_edit"]
    done = dee.work()
    assert (done["phase"], done["health_errors"], _runs_it(dee)) == ("done", {}, "dee") and _up(dee, "ivo", "dee")
    assert not set(WORKER_SUDO_DENY) & set(rules_on_disk(dee, "dee")[1]) and [name for name, _ in dee.lines] == ["dee"]


REGISTRY = {"names registered": "scan_registry", "names read": "read_registry_identity_bindings"}


@pytest.mark.parametrize("starts", [
    _native({"svc_activation_pause"}, "com.claudlobby.tea-shop.ivo.service"),
    *(lambda patch, case, name=name: _after(patch, operation, name) for name in ("_added_fleets", *REGISTRY.values())), _publication,
    _native({"svc_activation_start", "svc_activation_resume"}, "com.claudlobby.tea-shop.dee.service"),
    _native({"svc_activation_start", "svc_activation_resume"}, f"{CHECKIN}.timer")],
    ids=["stopped", "before the names", *REGISTRY, "published", "the bot", "the job"])
def test_a_job_cut_off_ends_with_the_new_lead_there_once(ivo, monkeypatch, starts):
    case, uid = ivo.computer.case, _number(ivo, "ivo")
    asked = ivo("Dee", "cast.dee")["request_id"]
    with monkeypatch.context() as patch:
        starts(patch, case)
        with pytest.raises(_Killed):
            case.run_job()
    apply_or_continue(case.installation, expected_request_id=asked)
    if read_update(case.installation)["phase"] != "done":
        case.run_job()
    done = read_update(case.installation)
    assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {})
    assert _same_team(ivo, IVO, "Dee", "cast.dee") and _runs_it(ivo) == "dee" and _number(ivo, "ivo") == uid
    assert _up(ivo, "ivo", "dee") and ivo.told()["bot_change"]["state"] == "done"
    assert [sum(name in unit for unit in case.native.states) for name in (CHECKIN, ".dee.")] == [1, 1]


def test_a_message_that_the_person_sends_the_first_bot_meanwhile_arrives_once(ivo, monkeypatch, capsys):
    """It is sent while that bot still leads and is down, and goes in once it is back and is led."""
    sent, typed = _sends_meanwhile(ivo, monkeypatch, capsys, "ivo", [(None, "ivo", "The shop sells tea, too.")], TEAM)
    ivo("Dee", "cast.dee")
    assert ivo.work()["phase"] == "done" and _runs_it(ivo) == "dee"
    assert sent == ["held"] and [(bot, body.rsplit("\n", 1)[1]) for bot, body in typed] == [("ivo", "The shop sells tea, too.")]
    (lead, words), (first, told) = ivo.lines
    assert (lead, first) == ("dee", "ivo") and "1 message sent during the restart reached its teammate." in words
    assert told == worked_alone("dee")


def test_a_change_that_did_not_happen_leaves_the_bot_as_it_was(ivo):
    file, was = ivo.file.read_bytes(), _kept(ivo)
    ivo("Dee", "cast.dee")
    ivo.waits_in_vain(f"{TEAM}/ivo")
    assert ivo.told()["bot_change"]["state"] == "refused" and (ivo.file.read_bytes(), _kept(ivo), _runs_it(ivo)) == (file, was, "ivo")
    assert _nothing_of(ivo, "dee") and ivo.told()["takes_bot"] == "needs_lead" and ivo.lines == []


def test_what_is_refused_before_any_card(ivo, monkeypatch):
    before = read_update(ivo.installation), ivo.file.read_bytes()
    # Only one that is made to lead can join; not even a chief of staff, which works for the person alone.
    for name, mark in (("Sol", "cast.sol"), ("Kit", "cast.ivo"), ("Max", "cast.max")):
        ivo.refuses("works_alone", name, mark)
    ivo.refuses("same_name", "Ivo", "cast.dee")
    with monkeypatch.context() as patch:
        patch.setattr(bot_edit, "takes_bot", lambda _team: "telegram")
        ivo.refuses("telegram", "Dee", "cast.dee")
    with monkeypatch.context() as patch:  # the file gives its bot more than the card has words for
        patch.setattr(bot_edit, "as_made", lambda *_args: False)
        ivo.refuses("permissions", "Dee", "cast.dee")
    for code in ("request_waits", "unreadable"):
        with monkeypatch.context() as patch:
            patch.setattr(team_lead, "_work", _raises(team_lead.RequestWaits("Buy it") if code == "request_waits" else AccessDenied(code)))
            assert ivo.refuses(code, "Dee", "cast.dee") in (None, {})  # one bot asks, so nobody has to say which
    assert (read_update(ivo.installation), ivo.file.read_bytes()) == before and _nothing_of(ivo, "dee")


def _raises(error):
    def refused(*_args):
        raise error
    return refused


def test_an_approval_that_nobody_used_is_named_and_one_that_comes_meanwhile_lapses_the_card(ivo, monkeypatch):
    before, given = read_update(ivo.installation), {f"perm_{n}": f"Page {n}" for n in range(1, 13)}

    def has(patch, some):
        patch.setattr(team_lead, "_work", lambda _access, _package, fleet, lead, was: (
            None, some, {}) if (fleet, lead, was) == (TEAM, None, "ivo") else pytest.fail("another bot's"))
    with monkeypatch.context() as patch:
        has(patch, given)
        ivo.refuses("preview_lapsed", "Dee", "cast.dee", cards=1, during=lambda: has(patch, {**given, "perm_13": "Page 13"}))
        assert ivo.channel.scopes[0]["others"][0]["no_longer"] == [
            WORK, MERGES, TELEGRAM, *(f"Use the yes that you gave it for \u201cPage {n}\u201d." for n in range(1, 11)),
            "Use 2 more that you gave it."]
        has(patch, {})
        ivo.refuses("request_waits", "Dee", "cast.dee", cards=1, during=lambda: patch.setattr(
            team_lead, "_work", _raises(team_lead.RequestWaits("Buy it"))))
        assert read_update(ivo.installation) == before
        # One that was used meanwhile changes nothing that the card said.
        has(patch, given)
        assert ivo("Dee", "cast.dee", during=lambda: has(patch, {"perm_1": "Page 1"}))["state"] == "bot_joining"


def test_a_bot_that_joins_has_no_work_and_no_approval_yet(team, monkeypatch):  # noqa: F811
    task, commit = team.task(), team.commit("task/shop-page")
    asked = team.ask_merge(task, "task/shop-page", commit)
    with pytest.raises(AccessDenied, match="^request_waits$") as refused:
        team_bot._unused(team.access, team.package, "example", "manager")
    assert type(refused.value) is AccessDenied
    _decide(team, asked, "approve")
    assert team.work_of(None) == ({"all": 1, "lead": 0, "was": 0}, {asked.permission_id: "Add the shop page"}, {})
    assert team_bot._unused(team.access, team.package, "example", "manager") == {asked.permission_id: "Add the shop page"}


# --- the updater's own checks -----------------------------------------------------------------------


def test_the_candidate_brings_this_lead_and_nothing_else(ivo, monkeypatch):
    """What the updater rendered, changed in one place each: only the approved bot, as the lead, gets through."""
    real, render, seen = bot_edit.prove_candidate, projects_edit._render, {}

    def prove(current, candidate, rendered, edit, **how):
        monkeypatch.setattr(bot_edit, "prove_candidate", real)
        real(current, candidate, rendered, edit, **how)
        after = {change.target: change.after for change in rendered.changes}

        def changed(name, state):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                replace(change, after=state) if change.target == name else change for change in rendered.changes])

        def other(name):
            return changed(f"{ivo.folder}/ivo/{name}", {**after[f"{ivo.folder}/ivo/{name}"], "sha256": "0" * 64})
        tools = after[f"{ivo.folder}/ivo/tools"]
        def ours(files):  # what this stage renders itself for the approved file, with that very change in it
            def rendered(package, snapshot, path, content, updated=None):
                made = render(package, snapshot, path, content, updated)
                return made if updated is None else SimpleNamespace(
                    effects=made.effects, inputs=made.inputs, contents=made.contents, changes={
                        change.target: change for change in files.changes})
            return rendered
        more = changed(f"{ivo.folder}/ivo/tools", {**tools, "files": {
            **tools["files"], "more.sh": {**next(iter(tools["files"].values())), "sha256": "0" * 64}}})
        tries = {"its rules": other(bot_edit.SETTINGS), "its text": other("CLAUDE.md"), "another file of it": other(".mcp.json"),
                 "one tool more": more, "one tool more, by this stage too": more, "another file, by this stage too": other(".mcp.json")}
        for what, files in tries.items():
            monkeypatch.setattr(projects_edit, "_render", ours(files) if what.endswith("too") else render)
            try:
                real(current, candidate, files, edit, **how)
            except MissionConflict:
                seen[what] = "refused"
            else:
                seen[what] = "taken"
        monkeypatch.setattr(projects_edit, "_render", render)
        for what, wrong in (("other rights", {**edit, "rights": "0" * 64}), ("another did", {**edit, "was": "sol"})):
            try:
                bot_edit.check_candidate(current, candidate, rendered, wrong, package=how["package"], candidate_source=how["candidate_source"])
            except MissionConflict:
                seen[what] = "refused"
    monkeypatch.setattr(bot_edit, "prove_candidate", prove)
    ivo("Dee", "cast.dee")
    assert set(seen.values()) == {"refused"} and len(seen) == 8, seen


def test_a_new_lead_is_taken_only_where_the_approved_change_says_whose_place_it_takes(ivo, monkeypatch):
    ivo("Dee", "cast.dee")
    edit = read_update(ivo.installation)["mission_edit"]
    # Everything else about it is as approved.
    monkeypatch.setattr(bot_edit, "prove_candidate", lambda *_args, proves, **_how: proves(None, None))
    monkeypatch.setattr(bot_edit, "_rights", lambda *_args: (edit["rights"], None))

    def check(edit):
        bot_edit.check_candidate(ivo.config(), None, None, edit, package=ivo.computer.case.native.package)
    check(edit)
    with pytest.raises(MissionConflict, match="what the bots may do differs"):
        check({key: value for key, value in edit.items() if key not in {"was", "was_uid"}})


def test_the_record_names_the_bot_that_led_with_its_number_or_the_change_is_not_one(ivo, monkeypatch):
    ivo("Dee", "cast.dee")
    record = read_update(ivo.installation)
    edit = record["mission_edit"]
    assert git_update._valid_edit(edit) and edit["was"] == "ivo"
    for wrong in ({"was": "dee"}, {"was": 1}, {"was_uid": None}, {"grows": False}, {"lead": "dee"}):
        assert not git_update._valid_edit({**edit, **wrong}), wrong
    for gone in ("was", "was_uid"):
        assert not git_update._valid_edit({key: value for key, value in edit.items() if key != gone}), gone
    assert git_update._valid_edit({key: value for key, value in edit.items() if key not in {"was", "was_uid"}})

    # What the registry step takes for the approved team: this lead, in the place of this bot with this number.
    monkeypatch.setattr(operation, "context_from_plan", lambda rendered, name, package: SimpleNamespace(fleet=rendered.fleets[name]))
    known = ivo.config()

    def added(manager="dee", **more):
        fleets = {TEAM: SimpleNamespace(manager=manager, bots={"ivo": None, "dee": None})}
        change = {key: value for key, value in {**edit, **more}.items() if value is not None}
        return operation._added_fleets({"mission_edit": change}, SimpleNamespace(fleets=fleets), known, None)
    assert added() == [TEAM]
    for wrong in ({"manager": "ivo"}, {"was": "sol"}, {"was_uid": "0"}, {"was": None, "was_uid": None}):
        with pytest.raises(UpdateError, match="the team's lead differs"):
            added(**wrong)
    assert added("ivo", was=None, was_uid=None) == [TEAM]  # a bot that joins a team which keeps its lead


LEAD, REST = "the registered lead differs from the approved change", "changed identities this computer already had"


@pytest.mark.parametrize("change,says", [
    (lambda team: team.update(manager="ivo", manager_uid=team["bots"]["ivo"]), LEAD),
    (lambda team: team.update(manager_uid="another"), LEAD),
    (lambda team: team["bots"].update(ivo="another"), REST), (lambda team: team.update(fleet_uid="another"), REST)])
def test_a_registry_that_says_anything_else_is_never_published(ivo, monkeypatch, change, says):
    from copy import deepcopy
    before, real = ivo.config(), operation.read_registry_identity_bindings
    ivo("Dee", "cast.dee")

    def changed(*args, **kwargs):
        identities = deepcopy(real(*args, **kwargs))
        change(identities["fleets"][TEAM])
        return identities
    with monkeypatch.context() as patch:
        patch.setattr(operation, "read_registry_identity_bindings", changed)
        with pytest.raises(UpdateError, match=says):
            ivo.work()
    assert ivo.config() == before
    apply_or_continue(ivo.installation)
    assert ivo.work()["phase"] == "done" and _runs_it(ivo) == "dee"


@pytest.mark.parametrize("work,words", [
    (None, "You run this team now. Until now ivo worked alone."),
    ({"all": 0, "lead": 0, "was": 0}, "You run this team now. Until now ivo worked alone. Open tasks: 0."),
    ({"all": 1, "lead": 0, "was": 1}, "You run this team now. Until now ivo worked alone. Open tasks: 1, of them 1 with ivo, which goes on "
                                      "with it and reports to you. You close them. Before you ask your person about a task that ivo "
                                      "has, read what ivo reports or ask ivo: the record can be older than the work."),
    ({"all": 3, "lead": 0, "was": 2}, "You run this team now. Until now ivo worked alone. Open tasks: 3, of them 2 with ivo, which goes on "
                                      "with them and reports to you. You close them. Before you ask your person about a task that "
                                      "ivo has, read what ivo reports or ask ivo: the record can be older than the work.")])
def test_what_the_new_lead_reads_first(work, words):
    assert first_lead("ivo", work) == words


def test_a_new_lead_is_told_that_it_leads_also_when_the_work_can_not_be_read(ivo, monkeypatch):
    ivo("Dee", "cast.dee")
    monkeypatch.setattr(lead_edit, "open_work", _raises(OSError()))
    assert ivo.work()["phase"] == "done" and ivo.lines[0][1].startswith(first_lead("ivo", None) + " Your team restarted")
