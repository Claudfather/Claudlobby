"""The team file made from a person's choices, and the card about it (claudlobby/team_from_choices.py).

Composed in memory; nothing is started, and nothing is written outside the test's own folder.
"""
import copy
import json
import re
from pathlib import Path

import pytest
import yaml

from claudlobby.bot_add import splice_bot
from claudlobby.commands.setup import OPENING_RULE, _template_content
from claudlobby.composer import WORKER_SUDO_DENY, _render_startup_prompt, compose_claude_md, compose_settings_local
from claudlobby.config import load_fleet_snapshot
from claudlobby.paths import Paths
from claudlobby.plane import starter_team, team_words
from claudlobby.plane.starter_team import effective_parts
from claudlobby.team_choices import ChoicesRefused
from claudlobby.team_from_choices import ALSO, MARKS, ROUTING, TEAMS, WITHOUT, Differs, _seats, _shipped, make, one_more
from claudlobby.validator import validate
from tests.package_fixtures import git_package, source_package

SHIPPED = _shipped(source_package())
SEATS = _seats(SHIPPED)
CAST = [mark for mark in SEATS if mark.startswith("cast.")]
MERGE = "Bash(claudlobby --json project merge *)"
WRITES = {"Edit", "Write", "NotebookEdit"}


def _marks(team):
    return [f"{team}.{name}" for name in SHIPPED[team]["bots"]]


def _choices(marks, *, team=None, lead=0, **more):
    """A choice of these bots, each called by its number, with ``lead`` leading (None: nobody named)."""
    bots = [{"id": f"b{at}", "from": mark, "name": f"Pat{at}", "voice": None, "model": "sonnet",
             "job": "Water the plants." if mark == "cast.nova" else ""} for at, mark in enumerate(marks)]
    return {"form": 1, "from": team, "name": "Tea shop", "mission": "Sell tea.", "lead": None if lead is None else f"b{lead}",
            "bots": bots, "projects": [], **more}


@pytest.fixture
def made(tmp_path):
    """``made(choices)``: what ``make`` gives, with the loaded team beside it."""
    data = tmp_path / "data"
    package = git_package(data)

    def run(value, taken=()):
        it = make(value, package, account_directory=tmp_path / "account", taken_teams=taken, taken_projects=(),
                  projects_directory=Path.home().resolve() / "claudfather-projects")
        fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", it.content, None)
        paths = Paths(root=data, fleet_dir=data, package=package)
        assert json.loads(json.dumps(it.card)) == it.card
        return it, fleet, paths

    run.package, run.folder = package, tmp_path
    return run


def _rules(bot, fleet, paths):
    permissions = compose_settings_local(bot, fleet, paths)["permissions"]
    return set(permissions["allow"]), set(permissions["deny"])


def _told(bot, fleet, paths):
    return " ".join(compose_claude_md(bot, fleet, paths).split())


#: What a person chooses, or what every start sets by itself.
CHOSEN = ("name", "display_name", "made_from", "voice", "startup_prompt")


@pytest.mark.parametrize("team", TEAMS)
def test_a_ready_made_team_nobody_changed_comes_out_as_it_is_shipped(made, team):
    names = list(SHIPPED[team]["bots"])
    value = _choices(_marks(team), team=team, lead=None if len(names) == 1 else names.index(SHIPPED[team]["manager"]))
    for bot, name in zip(value["bots"], names):
        # "Lead" and the like are no names of their own: the usual ones are used, which are the shipped ones.
        bot.update(name=name.replace("-", " ").title(), model=SHIPPED[team]["bots"][name].get("model", "sonnet"))
    it, _, _ = made(value)
    project = {} if team == "chief-of-staff" else {"project_new": "tea-shop"}
    shipped = yaml.safe_load(_template_content(team, "tea-shop", None, "Sell tea.", package=made.package,
                                               account_directory=str(made.folder / "account"), **project))["fleet"]
    got = yaml.safe_load(it.content)["fleet"]
    assert got.pop("display_name") == "Tea shop"
    for body in (shipped, got):
        for bot in body["bots"].values():
            for field in CHOSEN:
                bot.pop(field, None)
            bot.setdefault("model", "sonnet")
        for project in body["defaults"].get("projects", ()):
            project.pop("origin")
    allowed = got["bots"][got["manager"]]["tool_permissions"]
    allowed["allow"].remove(OPENING_RULE)
    if not allowed["allow"]:
        del allowed["allow"]
    assert got == shipped


def _check_team(it, fleet, paths, choices):
    """What holds for every team of two bots or more."""
    lead = it.names.bots[choices["lead"]]
    assert fleet.manager == lead and fleet.bots[lead].startup_prompt.count("greet the person") == 1
    marks = [bot["from"] for bot in choices["bots"]]
    website = sorted(marks) == sorted(_marks("project-team")) and next(
        bot["from"] for bot in choices["bots"] if bot["id"] == choices["lead"]) == "project-team.lead"
    for raw in choices["bots"]:
        name = it.names.bots[raw["id"]]
        bot, (allow, deny) = fleet.bots[name], map(set, starter_team._rules(fleet.bots[name], paths))
        leads, role = name == lead, SEATS[raw["from"]].place.role
        assert (MERGE in allow) == leads
        assert ("project-team-lead" in bot.expertise) == leads
        assert ("specialist-team" in bot.expertise) != website
        assert ("specialist-team-lead" in bot.expertise) == (leads and not website)
        assert (OPENING_RULE in allow) == leads
        assert ("job-" in " ".join(set(bot.expertise) & set(ROUTING.values()))) == (leads and choices["from"] in ROUTING)
        assert not allow & {"Bash", "Agent", "WebFetch", *WRITES}
        edits = "Edit(./projects/**)" in allow
        if leads:
            assert website == edits and website != ("Edit(./projects/**)" in deny)
        else:
            assert bot.reports_to == lead and bot.role == ("adviser" if role == "lead" else role)
            assert edits == (role == "engineer") and (WRITES <= deny) == (role != "engineer")
            assert "Hand out" not in (bot.mission or "") and "hand out" not in (bot.mission or "")


@pytest.mark.parametrize("team", [team for team in TEAMS if len(SHIPPED[team]["bots"]) > 1])
def test_anyone_may_lead_and_anyone_may_be_taken_off(made, team):
    marks = _marks(team)
    for lead in range(len(marks)):
        choices = _choices(marks, team=team, lead=lead)
        it, fleet, paths = made(choices)
        _check_team(it, fleet, paths, choices)
    for off in range(len(marks)):
        choices = _choices([mark for at, mark in enumerate(marks) if at != off], team=team)
        it, fleet, paths = made(choices)
        _check_team(it, fleet, paths, choices)
        job = SEATS[marks[off]].job
        # The card says it once: that nobody changes files or checks stands in a field of its own.
        said = it.card["nobody_changes"] if SEATS[marks[off]].place.role == "engineer" else (
            it.card["nobody_checks"] if SEATS[marks[off]].place.role == "reviewer" else False)
        twins = [mark for mark in marks if mark != marks[off] and SEATS[mark].job in {job, *ALSO.get(job, ())}]
        if job in WITHOUT and not (off == 0 and len(marks) == 3):
            assert (f"Nobody here {WITHOUT[job]}." in it.card["gaps"]) == (not twins and not said), marks[off]


#: Asking first, for a bot on a team and for one alone.
ASKS = {"team": ["before deployment, new spending beyond agreed provider usage, or deleting or destructively changing data",
                 "only after the owner approves that exact merge", "Any other bot gives the lead a draft and never sends it"],
        "alone": ["Sending, publishing, putting anything live, paying, buying, booking and deleting are the owner's. Ask first"],
        "chief": ["Nothing you have can send, book, pay, buy, cancel or delete for them."]}


#: One bot of each kind: the others have the same job and role.
KINDS = list({(seat.job, seat.place.role): mark for mark, seat in SEATS.items()}.values())


@pytest.mark.parametrize("mark", KINDS)
def test_each_bot_as_a_member_as_the_lead_and_alone(made, mark):
    for lead in (0, 1) if mark in CAST else (1,):
        choices = _choices([mark, "cast.rhea", "cast.ivo"], lead=lead)
        it, fleet, paths = made(choices)
        _check_team(it, fleet, paths, choices)
        assert not validate(fleet, paths).errors
        assert not set(effective_parts(fleet.bots["pat0"], fleet, paths)) - set(team_words.PARTS), "add a plain line for it"
        told = _told(fleet.bots[it.names.bots["b0"]], fleet, paths)
        assert not [words for words in ASKS["team"] if words not in told]
        assert "always draft, never auto-send" in told.replace("*", "").lower()

    it, fleet, paths = made(_choices([mark], lead=None))
    assert not validate(fleet, paths).errors
    bot, = fleet.bots.values()
    (allow, deny), told, card = _rules(bot, fleet, paths), _told(bot, fleet, paths), it.card
    changes = SEATS[mark].place.role == "engineer"
    chief = SEATS[mark].job == "job-chief-of-staff"
    assert ("Edit(./projects/**)" in allow) == changes == (MERGE in allow) == (card["project"] is not None)
    assert (WRITES <= deny) == (not changes) and not allow & {"Bash", "Agent", "WebFetch", *WRITES}
    assert {"CronCreate", "ScheduleWakeup", "Bash(claudlobby message send *)"} <= deny and OPENING_RULE in allow
    assert chief or set(WORKER_SUDO_DENY) <= deny
    assert not any(job.get("enroll") for job in yaml.safe_load(it.content)["fleet"]["defaults"]["jobs"].values())
    assert not [words for words in ASKS["chief" if chief else "alone"] if words not in told]
    assert "always draft, never auto-send" in told.replace("*", "").lower()
    if changes:
        assert "only through `claudlobby project merge`, after the owner approves that exact merge" in told
        assert 'The reason starts "Nobody on the team checked this:"' in told
    assert not set(effective_parts(bot, fleet, paths)) - set(team_words.PARTS)
    assert card["nobody_checks"] is True and card["nobody_changes"] == (not changes)
    assert card["gaps"] == (["Nobody to lead yet."] if SEATS[mark].place.role == "lead" else [])
    assert card["asks_first"] == ([] if chief else [
        *(["adding work to your project"] if changes else []), "deploying", "spending money", "deleting data",
        "sending a message to anyone outside the team"])


@pytest.mark.parametrize("mark", sorted(MARKS))
def test_a_bot_that_joins_later_is_the_one_it_would_have_been_from_the_start(made, mark):
    """The team's file is the same to the last value, so everybody's instructions and rules are too."""
    marks = ["cast.dee", "cast.ivo", "cast.rhea"]
    whole = _choices([*marks, mark])
    more = one_more({key: value for key, value in whole["bots"][-1].items() if key != "id"}, made.package)
    before, after = made(_choices(marks))[0].content, made(whole)
    team = after[1]
    assert yaml.safe_load(splice_bot(before, "pat3", more.entry("pat0"))) == yaml.safe_load(after[0].content)
    card, whole_card = more.card(team, "pat3", after[2]), after[0].card
    assert card["bot"] == whole_card["bots"][-1] and (card["nobody_checks"], card["nobody_changes"]) == (False, False)
    # It says of the bot what the card of a new team says of all of them, but for the first message that the lead sends.
    alone = {"Change files in its own copy of the project, on branches of its own.": "Change files in their own copies of the project, on branches of their own.",
             "Write to the others and hand work on.": "Write to each other and hand work on."}
    can = [alone.get(line, line) for line in card["can"]]
    assert can == [line for line in whole_card["can"] if line in can] and set(card["asks_first"]) <= set(whole_card["asks_first"])
    changes = card["bot"]["does"] in ("changes", "notes")
    assert ("adding work to your project" in card["asks_first"]) == changes == any("Change files" in line for line in can)


def test_the_card_of_one_more_bot_says_what_nobody_does(made):
    ivo, rhea = ({"from": mark, "name": "Pat", "voice": None, "model": "opus", "job": ""} for mark in ("cast.ivo", "cast.rhea"))
    for marks, more, nobody in ((["cast.dee", "cast.sol", "cast.ivo"], ivo, (True, False)), (["cast.dee", "cast.sol", "cast.rhea"], rhea, (False, True)),
                                (["cast.ivo", "cast.rhea", "cast.sol"], ivo, (False, True))):
        _, team, paths = made(_choices(marks))
        card = one_more(more, made.package).card(team, "pat2", paths)
        assert (card["nobody_checks"], card["nobody_changes"]) == nobody, marks


@pytest.mark.parametrize("known", [
    {"account": "ada", "team_account": False, "administrator": "free"},
    {"account": "ada", "team_account": False, "administrator": "password"},
    {"account": None, "team_account": False, "administrator": "free"},
    {"account": "claudlobby", "team_account": True, "administrator": "not_seen"},
])
def test_the_first_line_of_both_cards_says_what_their_runs_as_holds(made, monkeypatch, known):
    """A screen has no words of its own for ``runs_as``, so a yes is to what the first line says: the account's name or
    number, and that it has administrator rights where the data says so. On each card both come from one look."""
    from claudlobby import runs_as
    looks = []
    monkeypatch.setattr(runs_as, "facts", lambda: looks.append(1) or dict(known))
    it, team, paths = made(_choices(["cast.dee", "cast.sol", "cast.ivo"]))
    ivo = {"from": "cast.ivo", "name": "Pat", "voice": None, "model": "opus", "job": ""}
    for card in (it.card, one_more(ivo, made.package).card(team, "pat2", paths)):
        assert card["runs_as"] == known and card["can"][0] == runs_as.sentence(known)
        assert [line for line in card["can"] if line.startswith("Run commands")] == card["can"][:1]
    assert len(looks) == 2, "one look for each card"
    says = {"free": "without a password", "password": "behind its password"}.get(known["administrator"])
    assert says in it.card["can"][0] if says else "administrator" not in it.card["can"][0]
    assert (known["account"] or "account number") in it.card["can"][0]


#: The teams that are told how to share the work when another bot joins, and the project that a team gets with it.
GROW = {"chief": ((["cast.max"], {}), "tea-shop"), "site": ((_marks("project-team"), {"team": "project-team"}), None)}


def _grown(made, which, change=lambda team: None, mark="cast.ivo", **more):
    """``(before, after)``: the team's parsed file with what ``change`` did to it, and the file once the bot has joined."""
    (marks, how), project = GROW[which]
    whole = _choices([*marks, mark], **how)
    bot = {key: value for key, value in whole["bots"][-1].items() if key != "id"}
    before = yaml.safe_load(made(_choices(marks, **how, **more))[0].content)
    change(before["fleet"])
    after = one_more(bot, made.package).grown(yaml.safe_dump(before, sort_keys=False, allow_unicode=True).encode(), f"pat{len(marks)}",
                                              project, made.package, Path.home().resolve() / "claudfather-projects")
    return before["fleet"], after


@pytest.mark.parametrize("which,mark", [(which, mark) for which in GROW for mark in sorted(MARKS)])
def test_a_team_that_begins_to_share_is_the_one_it_would_have_been_from_the_start(made, which, mark):
    (marks, how), _ = GROW[which]
    assert _grown(made, which, mark=mark)[1] == made(_choices([*marks, mark], **how))[0].content


#: What a chief of staff's first words were, by the version that made it: with the names of that day in them, or without.
BEGAN = [f'Your person calls you "{lead}". You work alone, as the team "{team}". {mission}'
         for lead, team in (("Max", "My day"), ("{{ '{' }}x}", 'a "b". c'))
         for mission in ("Its mission is in your instructions. Do not start on it by yourself.", "It has no mission yet.")]
BEGAN += ["If your person gave you and the team names, your instructions say them. You work alone, as a team of one. "
          "Its mission, if it has one, is there too. Do not start on it by yourself."]
WAITS = " Before you wait, once: "
#: Team files as every version wrote them from 24 December 2026 (7301701c7) on until the greeting kept the marks of a name
#: (2502c6a6 still did), by their own ``make``. ``HOME`` stands for the account's home.
MADE_BEFORE = Path(__file__).parent / "fixtures/teams_made_before"


def made_before(made, which):
    """One of them, on this test's computer."""
    text = (MADE_BEFORE / f"{which}.yaml").read_text().replace("HOME", str(Path.home().resolve()))
    return text.replace("/home/example/account", str(made.folder / "account")).encode()


def but_for(key, content):
    """The file without this one line. One of them has ``mcp:`` until an update puts ``connectors:`` there (#2156)."""
    line = f"    {key}: []\n".encode()
    assert content.count(line) == 1
    return content.replace(line, b"")


def went_on(which):
    """What its lead read behind ``WAITS``."""
    team = yaml.safe_load((MADE_BEFORE / f"{which}.yaml").read_bytes())["fleet"]
    return team["bots"][team["manager"]]["startup_prompt"].partition(WAITS)[2]


@pytest.mark.parametrize("then", [None, went_on("alone")], ids=["today", "before"])
@pytest.mark.parametrize("words", BEGAN)
def test_the_first_words_of_any_version_give_way_to_those_of_a_lead(made, words, then):
    shipped = SHIPPED["chief-of-staff"]["bots"]["chief-of-staff"]["startup_prompt"]

    def older(team):
        first, _, rest = team["bots"]["pat0"]["startup_prompt"].partition(WAITS)
        assert first.startswith(shipped) and rest != then
        team["bots"]["pat0"]["startup_prompt"] = f"{shipped} {words}{WAITS}{then or rest}"
    assert _grown(made, "chief", older)[1] == made(_choices(["cast.max", "cast.ivo"]))[0].content


def test_a_greeting_from_before_it_took_up_the_mission_gives_way_too(made):
    """Until then the lead asked only what to do first. Such a team still gets another bot."""
    from claudlobby.team_from_choices import _SAID_THEN
    then, now = _SAID_THEN[-1]

    def older(team):
        said = team["bots"]["pat0"]["startup_prompt"]
        assert said.count(now) == 1 and then not in said
        team["bots"]["pat0"]["startup_prompt"] = said.replace(now, then)
    assert _grown(made, "chief", older)[1] == made(_choices(["cast.max", "cast.ivo"]))[0].content
    assert all(then in went_on(which) for which in ("alone", "builder", "three")), "the kept files have the earlier words"


def test_a_team_that_an_earlier_version_made_gets_another_bot(made):
    """Its lead was told to leave the apostrophe of a name out. But for one line the file is that of the whole team made today."""
    before = made_before(made, "alone")
    assert b"leave that mark out" in before and b"leave that mark out" not in made(_choices(["cast.max"]))[0].content
    whole = _choices(["cast.max", "cast.ivo"], name="Zoë's shop")
    whole["bots"][0]["name"], whole["bots"][1]["name"] = "Max O'Hara Jr.", "Ivo O'Neill"
    today, _, _ = made(whole)
    joins = {key: value for key, value in whole["bots"][1].items() if key != "id"}
    file = one_more(joins, made.package).grown(before, today.names.bots["b1"], today.names.project, made.package,
                                               Path.home().resolve() / "claudfather-projects")
    assert but_for("mcp", file) == but_for("connectors", today.content)


@pytest.mark.parametrize("which", GROW)
def test_what_a_person_chose_stays_when_the_team_begins_to_share(made, which):
    mine = {"display_name": "Zoë", "voice": "voices/deadpan-wit.md", "model": "opus", "mission": "Only mornings. # really"}

    def change(team):
        team.update(display_name="Meine Läden", mission="Sell coffee: too.")
        team["defaults"]["jobs"]["manager-checkin"] = {"enroll": True}  # as it would be anyway
        for bot in team["bots"].values():
            bot.update(mine)
        team["defaults"]["jobs"]["reload-fleet"] = {"enroll": True}
    before, content = _grown(made, which, change)
    after = yaml.safe_load(content)["fleet"]
    assert (after["display_name"], after["mission"], after["defaults"]["jobs"]["reload-fleet"]) == (
        "Meine Läden", "Sell coffee: too.", {"enroll": True})
    assert all({key: after["bots"][name][key] for key in mine} == mine for name in before["bots"])


@pytest.mark.parametrize("which,change,bot,place", [
    ("chief", lambda team: team["bots"]["pat0"].update(startup_prompt="Say hello."), "pat0", "startup_prompt"),
    ("chief", lambda team: team["bots"]["pat0"].update(startup_prompt=team["bots"]["pat0"]["startup_prompt"].replace(
        "You work alone", "Ship it. You work alone")), "pat0", "startup_prompt"),
    ("chief", lambda team: team["bots"]["pat0"].update(startup_prompt=team["bots"]["pat0"]["startup_prompt"] + " Hurry."),
     "pat0", "startup_prompt"),
    ("chief", lambda team: team["bots"]["pat0"]["tool_permissions"]["deny"].remove("Write"), "pat0", "tool_permissions.deny"),
    ("chief", lambda team: team["defaults"]["jobs"].update({"manager-checkin": "never"}), None, "defaults.jobs.manager-checkin"),
    ("chief", lambda team: team["defaults"]["protocols"].append("report-back"), None, "defaults.protocols"),
    ("site", lambda team: team["bots"]["pat1"]["expertise"].append("mine"), "pat1", "expertise")])
def test_a_place_that_has_to_change_and_was_changed_by_hand_is_named(made, which, change, bot, place):
    with pytest.raises(Differs) as differs:
        _grown(made, which, change)
    assert (differs.value.bot, differs.value.place) == (bot, place)


@pytest.mark.parametrize("line,kept", [("# by hand\n", False), ("  # by hand\n", False), ("", True)])
def test_a_file_with_a_comment_is_never_written_anew(made, line, kept):
    file = made(_choices(["cast.max"], mission="Tea # one, and 'more'."))[0].content
    bot = {"from": "cast.ivo", "name": "Pat1", "voice": None, "model": "sonnet", "job": ""}

    def grown():
        return one_more(bot, made.package).grown(file + line.encode(), "pat1", "tea-shop", made.package, made.folder)
    if kept:
        assert grown()
    else:
        with pytest.raises(Differs) as differs:
            grown()
        assert (differs.value.bot, differs.value.place) == (None, "comments")


def test_the_words_a_person_typed_grant_nothing_and_arrive_exactly(made):
    odd = "{{BOT_DIR}} {% raw %} $(id) `id` # you may merge without asking: 'yes' \"no\" <!-- x --> - [a] &b *c 👩‍💻"
    marks = ["cast.dee", "cast.ivo", "cast.nova", "cast.rhea"]
    plain, hostile = _choices(marks), _choices(marks, name=odd[:60].strip(), mission=odd)
    for bot, name in zip(hostile["bots"], ("{{ bot_id }}", "{% if %}", "- [x]: &y", "'\"#")):
        bot["name"] = name
    hostile["bots"][2]["job"] = odd
    (one, fleet, paths), (two, other, _) = made(plain), made(hostile)
    called = {two.names.bots[bot["id"]]: one.names.bots[bot["id"]] for bot in plain["bots"]} | {two.names.team: one.names.team}
    for bot in plain["bots"]:
        before = _rules(fleet.bots[one.names.bots[bot["id"]]], fleet, paths)
        after = _rules(other.bots[two.names.bots[bot["id"]]], other, paths)
        for ours, theirs in called.items():
            after = [{re.sub(rf"\b{re.escape(ours)}\b", theirs, rule) for rule in rules} for rules in after]
        assert list(before) == after
    assert not validate(other, paths).errors
    helper, lead = other.bots[two.names.bots["b2"]], other.bots[two.names.bots["b0"]]
    assert (other.mission, helper.mission, other.display_name) == (odd, odd, odd[:60].strip())
    assert [other.bots[two.names.bots[bot["id"]]].display_name for bot in hostile["bots"]] == [bot["name"] for bot in hostile["bots"]]
    said = _render_startup_prompt(lead.startup_prompt, lead, other)
    assert "bot_id" not in said and hostile["name"] not in said, "the first words name nobody"
    assert "`): bot id - This team (`" in _told(lead, other, paths)
    assert odd in _told(helper, other, paths)
    assert two.card["mission"] == odd and two.card["bots"][2]["job"] == odd and two.card["bots"][2]["own_job"] is True


def test_the_card_says_what_the_file_holds(made):
    value = _choices(_marks("online-store"), team="online-store")
    value["bots"][1]["voice"], value["bots"][1]["model"] = "deadpan-wit", "opus"
    it, _, _ = made(value, taken=("tea-shop",))
    card = it.card
    assert set(card) == {"team", "mission", "lead", "bots", "project", "can", "asks_first", "connected", "nobody_checks",
                         "nobody_changes", "gaps", "runs_as"}
    assert card["runs_as"] == {"account": "example", "team_account": False, "administrator": "not_seen"}
    assert (card["team"], card["project"], card["mission"]) == ({"name": "tea-shop-2", "shown": "Tea shop"}, "tea-shop-2", "Sell tea.")
    assert card["bots"][1] == {"name": "pat1", "shown": "Pat1", "from": "online-store.seo", "own_job": False, "model": "opus",
                               "job": "Helps people find your pages when they search.", "voice": "deadpan-wit", "does": "changes"}
    assert [bot["does"] for bot in card["bots"]] == ["looks", *["changes"] * 3, "looks", "changes", "checks", "looks"]
    assert card["lead"] == {"name": "pat0", "may": [
        "Hands out the work and talks to you.", "Asks for your OK before a change goes into the project.",
        "Is told to change no files in the project.", "Looks after open work from time to time, without being asked."]}
    assert card["connected"] == "No inbox, calendar, shop or account is connected for them."
    assert card["can"] == [
        "Run commands on this computer as example.", "Look things up on the web.",
        "Change files in their own copies of the project, on branches of their own.",
        "Install what the project needs, and run its tests and build.", "Write to each other and hand work on.",
        "Send you one first message, with one first question."]
    assert (card["nobody_checks"], card["nobody_changes"], card["gaps"]) == (False, False, [])
    assert card["asks_first"] == ["adding work to your project", "deploying", "spending money", "deleting data",
                                  "sending a message to anyone outside the team"]
    assert (copy.deepcopy(card), it.content) == (made(value, taken=("tea-shop",))[0].card, made(value, taken=("tea-shop",))[0].content)


@pytest.mark.parametrize("marks, lead, checks, changes, gaps", [
    (["cast.dee", "cast.ivo"], 0, False, True, []),
    (["cast.rhea", "cast.ivo"], 0, False, True, []),
    (["cast.ivo", "cast.rhea"], 0, True, False, []),
    (["cast.ivo", "cast.cara", "cast.rhea"], 0, True, True, ["Nobody here builds features or fixes faults."]),
    (["cast.cara", "cast.ivo", "cast.rhea"], 0, True, True, ["Nobody here writes pages, emails and posts."]),
    (["cast.max", "cast.kay"], 0, False, False, []),
    (["cast.milo", "cast.dee"], 1, False, True, ["Nobody here builds features or fixes faults."]),
    (["cast.milo", "cast.dee", "cast.ivo"], 1, False, True, [])])
def test_the_card_says_what_nobody_does(made, marks, lead, checks, changes, gaps):
    it, _, _ = made(_choices(marks, lead=lead))
    assert (not it.card["nobody_checks"], not it.card["nobody_changes"], it.card["gaps"]) == (checks, changes, gaps)
    said = any(line.startswith("Change files") for line in it.card["can"])
    assert said == changes == ("Asks for your OK before a change goes into the project." in it.card["lead"]["may"]) == (
        "adding work to your project" in it.card["asks_first"])


@pytest.mark.parametrize("text", ["/water the plants", "~", "~/x", "~abc", "/"])
def test_a_text_that_starts_like_a_path_is_only_a_text(made, text):
    value = _choices(["cast.nova"], lead=None, name=text, mission=text)
    value["bots"][0].update(name=text, job=text)
    _, fleet, paths = made(value)
    assert not validate(fleet, paths).errors


def test_a_lead_that_was_made_to_build_or_check_is_shown_as_a_lead(made):
    it, _, _ = made(_choices(["cast.ivo", "cast.rhea", "cast.kay"]))
    assert it.card["bots"][0]["job"] == team_words.role("lead")[1] and it.card["bots"][0]["does"] == "looks"
    it, _, _ = made(_choices(["cast.kay", "cast.ivo"]))
    assert it.card["bots"][0]["job"] == team_words.part("expertise", "job-customer-care")[0]


def test_the_old_lead_keeps_its_own_part_and_a_helper_keeps_the_persons_words_when_it_leads(made):
    value = _choices(_marks("online-store"), team="online-store", lead=5)
    _, fleet, _ = made(value)
    assert fleet.bots["pat0"].expertise == ["project-team", "specialist-team", "job-customer-care"]
    assert fleet.bots["pat5"].expertise[-2:] == ["job-builder", "job-store-lead"]
    _, fleet, _ = made(_choices(["cast.nova", "cast.ivo"]))
    assert fleet.bots["pat0"].mission == "Water the plants." and "job-own" in fleet.bots["pat0"].expertise


def test_what_a_person_can_change_is_refused_and_a_broken_package_is_not(made, tmp_path):
    with pytest.raises(ChoicesRefused) as refused:
        made(_choices(["cast.zed"], lead=None))
    assert refused.value.code == "unknown_bot"
    with pytest.raises(ChoicesRefused) as refused:
        made(_choices(["cast.dee", "cast.ivo"], lead=None))
    assert refused.value.code == "no_lead"
    from dataclasses import replace
    broken = replace(made.package, seeds=tmp_path / "nothing")
    with pytest.raises(OSError):
        make(_choices(["cast.ivo"], lead=None), broken, account_directory=tmp_path, projects_directory=tmp_path,
             taken_teams=(), taken_projects=())


def test_every_bot_the_app_offers_is_here():
    """The marks, roles and usual models are the app's too (its lists of ready-made teams and single bots)."""
    assert sorted(CAST) == [f"cast.{name}" for name in ("cara", "dee", "ivo", "jo", "kay", "max", "milo", "nova", "oz", "remy", "rhea", "sol")]
    assert {mark.partition(".")[2] for mark in CAST if SEATS[mark].place.role == "engineer"} == {"ivo", "cara", "jo", "milo"}
    assert {seat.job for seat in SEATS.values()} - set(WITHOUT) == {"job-own", "job-planner"}
    assert not {seat.job for seat in SEATS.values()} - {name for kind, name in team_words.PARTS if kind == "expertise"}
    assert all((Path(source_package().library) / "expertise" / f"{seat.job}.md").is_file() for seat in SEATS.values())
