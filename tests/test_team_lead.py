"""Another bot of a running team leads it, from the workspace: the file, what the two bots may do, the plan, the card and the
change (claudlobby/lead_edit.py, claudlobby/plane/team_lead.py), the computer run's lead intent, and what the overview read
tells of it.

The running team is that of tests/test_team_bot.py: started by the computer run, with the updater's own stages and the real
team file. ``leads(name)`` is the website's run that asks for another lead.
"""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import application_messages, composer, context, git_update, lead_edit, message_operations
from claudlobby import git_projects as gp
from claudlobby import update_operation as operation
from claudlobby.bot_left import left_rules
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands import owner_stdio
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import MissionConflict, apply_or_continue, read_update
from claudlobby.message_transport import SESSION_ABSENT, TransportOutcome
from claudlobby.planned_restart import called, led_until_now, new_lead, worked_alone
from claudlobby.plane import sampler, team_answer, team_lead, team_projects, team_running
from claudlobby.plane.owner_access import AccessDenied
from claudlobby.runtime_admission import RuntimeIdentity
from claudlobby.stdio_json import wire
from claudlobby.team_choices import BOTS_MAX, takes_lead
from claudlobby.team_from_choices import TEAMS, Differs, as_made, led_by, without
from tests.test_add_team_or_bot import _Killed, _native, _publication
from tests.test_message_write_cli import _human
from tests.test_projects_edit import from_git_checkouts
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_write_cli import _call
from tests.test_team_answer import Team, permissions, tasks, tmp_path  # noqa: F401
from tests.test_team_bot import GIVES, TEAM, _kept, _rules, joining
from tests.test_team_from_choices import SEATS, SHIPPED, _choices, _marks, but_for, made, made_before, went_on  # noqa: F401
from tests.test_team_from_choices import _rules as rules_of
from tests.test_team_projects import Channel
from tests.test_team_run_choices import computer  # noqa: F401

WORK, MERGE, CARE, TELEGRAM, RAISE = (line for line, _, _ in lead_edit._LEADS)
PROJECT, ELSEWHERE = lead_edit.CHANGES_PROJECT, lead_edit.WRITES_ELSEWHERE
LEADS = [WORK, MERGE, CARE, TELEGRAM, RAISE]

# --- the file, and what the two may do --------------------------------------------------------------


def _first(team):
    return list(SHIPPED[team]["bots"]).index(SHIPPED[team]["manager"])


SWAPS = [(team, other) for team in TEAMS for other in range(len(SHIPPED[team]["bots"])) if other != _first(team)]


def _led(made, content, name):  # noqa: F811
    return led_by(content, name, made.package, Path.home().resolve() / "claudfather-projects")


def _as_made(made, content, paths):  # noqa: F811
    return as_made(made.folder / "fleet.yaml", content, paths, made.package, Path.home().resolve() / "claudfather-projects")


@pytest.mark.parametrize("team,other", SWAPS)
def test_any_bot_may_lead_and_every_rule_that_changes_hands_is_on_the_card(made, team, other):  # noqa: F811
    """The file is that of the same team made with this lead, and the way back gives the first one again."""
    marks, first = _marks(team), _first(team)
    was, old, paths = made(_choices(marks, team=team, lead=first))
    now, new, _ = made(_choices(marks, team=team, lead=other))
    after = _led(made, was.content, f"pat{other}")
    assert after == now.content and _led(made, after, f"pat{first}") == was.content and _as_made(made, after, paths)
    before, then = ({name: rules_of(bot, fleet, paths) for name, bot in fleet.bots.items()} for fleet in (old, new))
    lines = {name: lead_edit.trades(before[name], then[name], set(before) - {name}) for name in (f"pat{other}", f"pat{first}")}
    changed_files = SEATS[marks[other]].place.role == "engineer"
    assert lines[f"pat{other}"] == ((LEADS, [PROJECT]) if changed_files else ([*LEADS, ELSEWHERE], []))
    assert lines[f"pat{first}"] == ([], [*LEADS, *([PROJECT] if team == "project-team" else []), ELSEWHERE])
    assert all(before[name] == then[name] for name in before if name not in lines)
    # The way back gives back exactly what was taken, line for line.
    for name, (can, no_longer) in lines.items():
        assert lead_edit.trades(then[name], before[name], set(before) - {name}) == (no_longer, can)


def test_there_are_swaps_to_look_at():
    assert len(SWAPS) == 27


@pytest.mark.parametrize("at", range(4))
def test_a_rule_that_belongs_to_no_line_refuses(at):
    kinds = [set(), set(), set(), set()]
    kinds[at].add("Bash(another command *)")
    with pytest.raises(ValueError, match="another command"):
        lead_edit.trades((kinds[0], kinds[1]), (kinds[2], kinds[3]), {"zoe"})


def test_only_the_greeting_of_a_new_team_changes_hands_without_a_line():
    greets = {"Bash(claudlobby --json message open --text *)"}
    assert lead_edit._ONLY_AT_THE_START == greets
    assert lead_edit.trades((set(), set()), (greets, set()), ()) == lead_edit.trades((greets, set()), (set(), set()), ()) == ([], [])
    for before, after in (((set(), greets), (set(), set())), ((set(), set()), ({"Bash(claudlobby --json message open *)"}, set()))):
        with pytest.raises(ValueError):  # a rule against it, or a wider one
            lead_edit.trades(before, after, ())


def test_administrator_rights_have_a_line_of_their_own():
    keeps = set(composer.WORKER_SUDO_DENY)
    assert lead_edit.trades((set(), keeps), (set(), set()), ()) == ([RAISE], [])
    assert lead_edit.trades((set(), set()), (set(), {min(keeps)}), ()) == ([], [RAISE])
    assert not any(keeps & (allows | denies) for line, allows, denies in lead_edit._LEADS if line != RAISE)


@pytest.mark.parametrize("allow,deny,new_allow,new_deny", [
    (set(), set(), {"Edit"}, set()), (set(), set(), {"Write"}, set()),  # an allow of its own, beside the ones about the project
    (set(), {"Edit", "Write", "NotebookEdit"}, set(), {"Edit", "Write"}), (set(), {"Edit"}, set(), set()),  # not all three
    (set(), set(), set(), {lead_edit._PROJECT}), (set(), {"Edit"}, {lead_edit._PROJECT}, {"Edit"}),  # without what it is said by
    (set(), {"Bash(sudo *)"}, {"Bash(sudo *)"}, set())])  # one word on both sides: only the rule against it has a line
def test_a_rule_that_only_looks_like_one_of_a_line_refuses(allow, deny, new_allow, new_deny):
    assert "Bash(sudo *)" in composer.WORKER_SUDO_DENY
    for before, after in (((allow, deny), (new_allow, new_deny)), ((new_allow, new_deny), (allow, deny))):
        with pytest.raises(ValueError):
            lead_edit.trades(before, after, ())


def test_the_care_for_a_bot_that_is_not_of_this_team_belongs_to_no_line():
    care = {"Bash(claudlobby --json bot stop zoe)"}
    assert lead_edit.trades((set(), set()), (care, set()), {"zoe"}) == ([CARE], [])
    with pytest.raises(ValueError):
        lead_edit.trades((set(), set()), (care, set()), {"rhea"})


def _changed(content, change):
    document = yaml.safe_load(content)
    change(document["fleet"])
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode()


#: What a lead's first words were, by the version that made it: with the names of that day in them, or without.
BEGAN = [f'Your person calls you "{lead}". You lead the team "{team}". {mission}'
         for lead, team in (("Kay", "Tea shop"), ("{{ '{' }}x}", 'a "b". c'))
         for mission in ("Its mission is in your instructions. Do not start on it by yourself.", "It has no mission yet.")]
BEGAN += ["If your person gave you and the team names, your instructions say them. You lead this team. "
          "Its mission, if it has one, is there too. Do not start on it by yourself."]
WAITS = " Before you wait, once: "


@pytest.mark.parametrize("then", [None, went_on("three")], ids=["today", "before"])
@pytest.mark.parametrize("words", BEGAN)
def test_the_first_words_of_any_version_go_to_the_new_lead_in_todays(made, words, then):  # noqa: F811
    marks = _marks("online-store")
    was = made(_choices(marks, team="online-store"))[0].content

    def older(team):
        first, _, rest = team["bots"]["pat0"]["startup_prompt"].partition(WAITS)
        assert rest != then
        start = first[:first.index("Your person" if "Your person calls you" in first else "If your person")]
        team["bots"]["pat0"]["startup_prompt"] = f"{start}{words}{WAITS}{then or rest}"
    assert _led(made, _changed(was, older), "pat1") == made(_choices(marks, team="online-store", lead=1))[0].content


def test_a_team_that_an_earlier_version_made_gets_another_lead(made):  # noqa: F811
    """Its lead was told to leave the apostrophe of a name out. But for one line the file is that of the team made today."""
    whole = _choices(["cast.dee", "cast.ivo", "online-store.reviewer"], name="Zoë's shop", lead=1)
    for bot, name in zip(whole["bots"], ("Dée", "Ivo O'Hara Jr.", "Prue")):
        bot["name"] = name
    today, _, paths = made(whole)
    after = _led(made, made_before(made, "three"), "ivo-o-hara-jr")
    assert but_for("mcp", after) == but_for("connectors", today.content) and _as_made(made, after, paths)


def test_what_a_person_chose_stays_with_each_bot(made):  # noqa: F811
    marks = ["cast.dee", "cast.nova", "cast.ivo"]
    was = made(_choices(marks))[0].content
    mine = {"display_name": "Zoë", "voice": "voices/deadpan-wit.md", "model": "opus"}

    def change(team):
        team.update(display_name="Meine Läden", mission="Sell coffee: too.")
        team["bots"]["pat0"].update(mine)
        team["bots"]["pat1"].update({**mine, "mission": "Only mornings. # really"})
    after, by_hand = (yaml.safe_load(file)["fleet"] for file in (
        _led(made, _changed(was, change), "pat1"), _changed(_led(made, was, "pat1"), change)))
    assert (after["manager"], after["display_name"], after["mission"]) == ("pat1", "Meine Läden", "Sell coffee: too.")
    assert all({key: after["bots"][name][key] for key in mine} == mine for name in ("pat0", "pat1"))
    assert after["bots"]["pat1"]["mission"] == "Only mornings. # really"
    # The new lead's first words name nobody, so nothing tells the two ways apart.
    assert "Zoë" not in after["bots"]["pat1"]["startup_prompt"] and after == by_hand


@pytest.mark.parametrize("change,bot,place", [
    (lambda team: team["bots"]["pat0"].update(startup_prompt="Say hello."), "pat0", "startup_prompt"),
    (lambda team: team["bots"]["pat0"].update(startup_prompt=team["bots"]["pat0"]["startup_prompt"].replace(WAITS, f" Hum.{WAITS}")),
     "pat0", "startup_prompt"),
    (lambda team: team["bots"]["pat0"]["tool_permissions"]["deny"].clear(), "pat0", "tool_permissions.deny"),
    (lambda team: team["bots"]["pat1"]["expertise"].append("mine"), "pat1", "expertise"),
    (lambda team: team["bots"]["pat1"].update(reports_to="pat2"), "pat1", "reports_to")])
def test_a_place_that_has_to_change_and_was_changed_by_hand_is_named(made, change, bot, place):  # noqa: F811
    was = made(_choices(_marks("online-store"), team="online-store"))[0].content
    with pytest.raises(Differs) as differs:
        _led(made, _changed(was, change), "pat1")
    assert (differs.value.bot, differs.value.place) == (bot, place)
    with pytest.raises(Differs) as differs:
        _led(made, was + b"# by hand\n", "pat1")
    assert (differs.value.bot, differs.value.place) == (None, "comments")


@pytest.mark.parametrize("what", [None, "a rule for a bot that stays", *GIVES])
def test_a_team_that_was_given_more_by_hand_is_not_as_made(made, what):  # noqa: F811
    was, _, paths = made(_choices(_marks("online-store"), team="online-store"))
    more = {None: lambda team: None, **GIVES, "a rule for a bot that stays": lambda team: team["bots"]["pat2"].setdefault(
        "tool_permissions", {}).setdefault("allow", []).append("Bash(git push *)")}
    assert _as_made(made, _changed(_led(made, was.content, "pat1"), more[what]), paths) is (what is None)


@pytest.mark.parametrize("change,said", [
    (lambda team: None, "yes"), (lambda team: team["bots"]["pat0"].update(telegram={"chat": "1"}), "telegram"),
    (lambda team: team["defaults"].update(channels=["telegram"]), "telegram"),
    (lambda team: team["defaults"].update(telegram={"chat": "1"}), "telegram"),
    (lambda team: team["bots"]["pat1"].update(channels=["telegram"]), "yes"),
    (lambda team: team["bots"]["pat1"].pop("made_from"), "made_another_way"),
    (lambda team: [team["bots"].pop(name) for name in list(team["bots"]) if name != "pat0"], "one_bot")])
def test_whether_another_bot_can_lead(made, change, said):  # noqa: F811
    team = yaml.safe_load(made(_choices(_marks("online-store"), team="online-store"))[0].content)["fleet"]
    change(team)
    assert takes_lead(team) == said


# --- a running team ---------------------------------------------------------------------------------


@pytest.fixture
def leads(computer, monkeypatch):  # noqa: F811
    """The running team of ``joining``, and in ``leads.lines`` what each bot is told once the change is through."""
    join = joining(computer, monkeypatch)

    def run(lead="zoe", *, fleet=join.team, state=None, ssh=None, during=None, decline=False):
        run.channel = Channel(during=during, decline=decline)
        asked, consent = {"fleet": fleet, "lead": lead}, StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._lead_run(computer.computer.paths(), computer.access, computer.case.native.package,
                                   state or "started", asked, consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, set_lead=asked), computer.computer.paths(),
                                  computer.access, consent=consent, profile=computer.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)
        return refused.value.data

    # These bots have no session: the look says so of the ones in ``down``, and that the others answer.
    run.down = set()
    monkeypatch.setattr(sampler, "look_once", lambda _root, panes: [
        {**pane, "status": "gone" if pane["bot"] in run.down else "up"} for pane in panes])
    run.lines = []
    monkeypatch.setattr(operation, "_notify_lead", lambda context, _package, words, _request, event="team_restarted":
                        run.lines.append((context.fleet.manager, words)))
    run.refuses, run.computer = refuses, computer
    for name in ("team", "installation", "waits_in_vain", "file", "folder", "work", "told", "config"):
        setattr(run, name, getattr(join, name))
    return run


def _runs_it(leads):
    """The bot that runs the team, by its file, the published configuration and the registry."""
    config = leads.config()
    known = config["identities"]["fleets"][TEAM]
    assert known["manager_uid"] == known["bots"][known["manager"]]
    file = yaml.safe_load(leads.file.read_bytes())["fleet"]
    assert file["manager"] == known["manager"] == yaml.safe_load(config["fleets"][TEAM]["fleet"])["fleet"]["manager"]
    return file["manager"]


def test_another_bot_leads_on_one_card(leads):
    file, was, before = leads.file.read_bytes(), _kept(leads), {name: _rules(leads, name) for name in ("dee", "zoe", "rhea")}
    assert (leads.told()["takes_lead"], leads.told()["lead_change"], _runs_it(leads)) == ("yes", None, "dee")
    data = leads()
    (card,) = leads.channel.scopes
    assert leads.channel.cards == ["set_lead"] and card.keys() == {*team_lead.CARD_KEYS, "names"}
    assert leads.channel.long and leads.channel.expiries == [card["expires_at"]]
    assert sorted((row["fleet"], row["bot"], row["step"]) for row in card["bots"]) == [
        (TEAM, "dee", "none"), (TEAM, "rhea", "none"), (TEAM, "zoe", "none")]
    assert {key: card[key] for key in card.keys() - {"bots", "expires_at", "request_id"}} == {
        "fleet": TEAM, "lead": "zoe",
        "leads": ["Hands out the work and talks to you.", "Is told to change no files in the project.",
                  "Looks after open work from time to time, without being asked."],
        "was": {"name": "dee", "shown": "Dee", "from": "cast.dee", "own_job": False, "model": "sonnet", "voice": None,
                "does": "looks", "job": "Takes a request apart: what comes first, and what could go wrong."},
        "others": [{"bot": "zoe", "can": LEADS, "no_longer": [PROJECT]}, {"bot": "dee", "can": [], "no_longer": [*LEADS, ELSEWHERE]}],
        "nobody_checks": False, "nobody_changes": True, "open": {"all": 0, "lead": 0, "was": 0}, "again": [], "again_more": 0,
        "names": {"teams": {TEAM: "Online store"}, "bots": {f"{TEAM}/{name}": shown for name, shown in (
            ("dee", "Dee"), ("rhea", "Rhea"), ("zoe", "Zo\u00eb"))}}}
    record = read_update(leads.installation)
    assert data == {"state": "lead_changing", "request_id": card["request_id"]} and record["request_id"] == card["request_id"]
    assert record["mission_edit"]["authority"].startswith("workspace-card:")

    # Until the updater has it nothing changed, and nothing else can begin.
    change = {"request_id": card["request_id"], "lead": "zoe", "was": "dee", "busy": []}
    assert leads.told()["lead_change"] == {**change, "state": "changing"} and leads.file.read_bytes() == file
    leads.refuses("busy", "rhea")
    done = leads.work()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and leads.told()["lead_change"] == {**change, "state": "done"}
    assert leads.told()["takes_lead"] == "yes" and _runs_it(leads) == "zoe"
    states = leads.computer.case.native.states
    assert all(states[f"com.claudlobby.{TEAM}.{name}.service"].endswith(" active") for name in before)

    # The third bot: whom it reports to, and nothing that it may do.
    now = _kept(leads)
    assert now.keys() == was.keys() and {file for name, file in was if name == "rhea" and was[name, file] != now[name, file]} == {
        "CLAUDE.md", "bot.conf"}
    after = {name: _rules(leads, name) for name in before}
    assert after["rhea"] == before["rhea"]
    assert all(set(left_rules(leads.computer.root)) <= set(rules[name][1]) for rules in (before, after) for name in rules)
    assert {MERGE_RULE in after[name][0]: name for name in ("dee", "zoe")} == {False: "dee", True: "zoe"}
    # What each of the two reads first; the other lines come from the restart as for every change.
    assert leads.lines == [
        ("zoe", "You run this team now. Before that it was dee. Open tasks: 0. Your team restarted for a change of who runs a team "
                "and is back. Carry on with your work."),
        ("dee", "From now on Zo\u00eb (zoe) runs this team. Hand it what you can't finish. If you asked for an approval as the lead and didn't use it, "
                "zoe has to ask for it anew. If your person asks you for new work, a review or an approval, tell them at once that zoe "
                "runs the team now and is the one to ask. Don't pass the request on: zoe can't take it from you.")]

    # And back: the same file and the same rules as before.
    leads.refuses("already_set", "zoe")
    leads("dee")
    assert leads.channel.scopes[0]["was"]["does"] == "changes" and not leads.channel.scopes[0]["nobody_changes"]
    assert leads.work()["phase"] == "done" and (leads.file.read_bytes(), _runs_it(leads)) == (file, "dee")
    assert {name: _rules(leads, name) for name in before} == before


def _sends_meanwhile(join, monkeypatch, capsys, led, says, fleet=TEAM):
    """The updater's own stages, with a message sent while every bot is down and ``led`` still runs the team: ``says`` has
    who sends it (None for the person at the computer), to whom and the words. Gives what each send answered, and what was
    typed into which window."""
    case, root, sent, typed = join.computer.case, join.computer.root, [], []
    down, mark, resume, send = [], operation._mark_restarting, operation._resume_restarted, message_operations.send_message

    def screen(_package, destination, *, body, **_options):
        if down:
            return TransportOutcome("failed", reason=SESSION_ABSENT)
        typed.append((destination.session, body))
        return TransportOutcome("submitted", "sha256:" + "0" * 64, len(body), 0)

    def say(sender, recipient, words):
        with monkeypatch.context() as patch:
            _human(patch, join.installation)
            package, installation = case.native.package, join.installation
            identity = RuntimeIdentity(installation.cli, installation.native, "", installation, package.source_revision)
            patch.setattr(context, "get_resources", lambda: package)
            patch.setattr(RuntimeIdentity, "current", classmethod(lambda cls: identity))
            where = {} if sender is None else {
                "FLEET_NAME": fleet, "BOT_ID": sender, "CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(root / f"local/{fleet}"),
                "BOT_DIR": str(join.folder / sender)}
            for key, value in where.items():
                patch.setenv(key, value)
            sent.append(_call(capsys, root, *(("--fleet", fleet) if sender is None else ()), "message", "send", "--to", recipient,
                              "--text", words, "--request-id", str(uuid4()))["data"]["delivery"])

    def told(record):
        mark(record)
        down.append(True)
        assert join.config()["identities"]["fleets"][fleet]["manager"] == led
        for each in says:
            say(*each)
    monkeypatch.setattr(operation, "_mark_restarting", told)
    monkeypatch.setattr(operation, "_resume_restarted", lambda *args: (down.clear(), resume(*args))[1])
    monkeypatch.setattr(message_operations, "send_message", lambda *args, **options: send(
        *args, **{**options, "transport": screen, "notify": lambda *a, **k: None, "clear": lambda *a, **k: None}))
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *args, **options: None)
    monkeypatch.setattr(application_messages, "_RECEIPT_WAIT_S", 0)
    return sent, typed


def test_another_bot_leads_whatever_the_modes_of_the_two_checkouts(leads, tmp_path, monkeypatch):  # noqa: F811
    """As for one more bot (tests/test_team_bot.py): the skills that the new lead gains come from two checkouts of one version."""
    case, was = leads.computer.case, _kept(leads)["zoe", ".claude/skills"]["files"]
    _, outcomes = from_git_checkouts(case, case.native.package, tmp_path / "checkouts", monkeypatch, lead_edit)
    leads()
    done, skills = leads.work(), _kept(leads)["zoe", ".claude/skills"]["files"]
    assert outcomes and not any(outcomes)
    assert (done["phase"], done["health_errors"]) == ("done", {}) and _runs_it(leads) == "zoe"
    assert skills.keys() - was.keys() and {file["mode"] for file in skills.values()} <= {0o644, 0o755}


def test_a_message_sent_while_the_team_restarts_for_another_lead_arrives_once(leads, monkeypatch, capsys):
    """The whole way: the card, the updater's own stages, and the commands of a bot and of the person at the computer. All bots
    are down when they send, and the lead that the message was sent under leads no more when it goes in."""
    began = {"dee": "I asked you before the change.", "zoe": "The list is ready.", "rhea": "Is the shop open on Sunday?"}
    sent, typed = _sends_meanwhile(leads, monkeypatch, capsys, "dee", [
        (sender, recipient, began[recipient]) for sender, recipient in (("rhea", "dee"), ("rhea", "zoe"), (None, "rhea"))])
    leads()
    assert leads.work()["phase"] == "done" and _runs_it(leads) == "zoe"
    assert sent == ["held"] * 3 and {bot: body.rsplit("\n", 1)[1] for bot, body in typed} == began and len(typed) == 3
    lead, words = leads.lines[0]
    assert lead == "zoe" and "3 messages sent during the restart reached their teammates." in words


MERGE_RULE = "Bash(claudlobby --json project merge *)"


def test_the_one_that_checks_may_lead_and_the_card_says_that_nobody_checks(leads):
    leads.refuses("declined", "rhea", cards=1, decline=True)
    card = leads.channel.scopes[0]
    assert card["nobody_checks"] and not card["nobody_changes"]
    assert card["others"][0] == {"bot": "rhea", "can": [*LEADS, ELSEWHERE], "no_longer": []}
    assert _runs_it(leads) == "dee" and leads.told()["lead_change"] is None


def test_a_job_cut_off_after_the_first_stop_ends_with_the_new_lead(leads, monkeypatch):
    case = leads.computer.case
    for lead, starts in (("zoe", _native({"svc_activation_pause"}, f"com.claudlobby.{TEAM}.rhea.service")), ("rhea", _publication),
                         ("dee", _native({"svc_activation_start", "svc_activation_resume"}, f"com.claudlobby.{TEAM}.dee.service"))):
        asked = leads(lead)["request_id"]
        with monkeypatch.context() as patch:
            starts(patch, case)
            with pytest.raises(_Killed):
                case.run_job()
        apply_or_continue(case.installation, expected_request_id=asked)
        if read_update(case.installation)["phase"] != "done":
            case.run_job()
        done = read_update(case.installation)
        assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {}), lead
        assert _runs_it(leads) == lead and leads.told()["lead_change"]["state"] == "done"
        assert all(case.native.states[f"com.claudlobby.{TEAM}.{bot}.service"].endswith(" active") for bot in ("dee", "zoe", "rhea"))


def test_the_candidate_brings_this_lead_and_nothing_else(leads, monkeypatch):
    """What the updater rendered, changed in one place each: only the approved change of the lead gets through."""
    real, seen = lead_edit.prove_candidate, {}

    def prove(current, candidate, rendered, edit, **how):
        monkeypatch.setattr(lead_edit, "prove_candidate", real)
        real(current, candidate, rendered, edit, **how)
        units, after = candidate["units"], {change.target: change.after for change in rendered.changes}
        home = {bot: f"{leads.folder}/{bot}" for bot in ("dee", "zoe", "rhea")}

        def changed(name, state):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                replace(change, after=state) if change.target == name else change for change in rendered.changes])

        def tree(bot, name, file, drop=False):
            target = f"{home[bot]}/{name}"
            files = {**after[target]["files"]}
            files.pop(file) if drop else files.update({file: {**next(iter(files.values())), "sha256": "0" * 64}})
            return changed(target, {**after[target], "files": files})

        def other(bot, name):
            return changed(f"{home[bot]}/{name}", {**after[f"{home[bot]}/{name}"], "sha256": "0" * 64})
        (unit, *_) = [unit for unit in units if unit["bot"] == "zoe"]
        settings, skills = ".claude/settings.local.json", ".claude/skills"
        tries = {
            "the service of the new lead": ([{**row, "sha256": "0" * 64} if row is unit else row for row in units], rendered),
            "another name of its service": ([{**row, "label": "x"} if row is unit else row for row in units], rendered),
            "one service more": (units + [{**unit, "bot": "max"}], rendered),
            "one service less": ([row for row in units if row["bot"] != "rhea"], rendered),
            "the rules of the new lead": (units, other("zoe", settings)), "the rules of the old lead": (units, other("dee", settings)),
            "the rules of another bot": (units, other("rhea", settings)), "the text of another bot": (units, other("rhea", "CLAUDE.md")),
            "one skill more for the new lead": (units, tree("zoe", skills, "more/SKILL.md")),
            "a skill of another bot": (units, tree("rhea", skills, next(iter(after[f"{home['rhea']}/{skills}"]["files"])))),
            "a tool of the new lead": (units, tree("zoe", "tools", next(
                name for name in after[f"{home['zoe']}/tools"]["files"] if name != "github-signature.json"))),
            "one tool more for the old lead": (units, tree("dee", "tools", "more.sh")),
            "the tools open to others": (units, changed(f"{home['zoe']}/tools", {**after[f"{home['zoe']}/tools"], "mode": 0o777}))}
        for what, (rows, files) in tries.items():
            try:
                real(current, {**candidate, "units": rows}, files, edit, **how)
            except MissionConflict:
                seen[what] = "refused"
            else:
                seen[what] = "taken"
        for what, wrong in (("other rights", {"rights": "0" * 64}), ("another lead", {"lead": "rhea"}), ("another old lead", {"was": "rhea"})):
            try:
                lead_edit.check_candidate(current, candidate, rendered, {**edit, **wrong}, package=how["package"],
                                          candidate_source=how["candidate_source"])
            except MissionConflict:
                seen[what] = "refused"
    monkeypatch.setattr(lead_edit, "prove_candidate", prove)
    leads()
    assert set(seen.values()) == {"refused"} and len(seen) == 16, seen


def test_only_the_lead_of_this_team_changes_in_the_registry():
    known = {"host_uid": "h", "fleets": {
        TEAM: {"fleet_uid": "f", "manager": "dee", "manager_uid": "1", "bots": {"dee": "1", "zoe": "2"}},
        "shop": {"fleet_uid": "g", "manager": "kay", "manager_uid": "3", "bots": {"kay": "3"}}}}
    edit = {"kind": "lead", "fleet": TEAM, "lead": "zoe", "lead_uid": "2", "was": "dee", "was_uid": "1"}
    after = lead_edit.identities_with(known, edit)
    assert after == {**known, "fleets": {**known["fleets"], TEAM: {**known["fleets"][TEAM], "manager": "zoe", "manager_uid": "2"}}}
    assert all(lead_edit.identities_with(known, other) is known for other in (None, {"kind": "bot"}, {}))
    for wrong in ({"was": "zoe"}, {"was_uid": "2"}, {"lead_uid": "1"}, {"lead": "dee", "lead_uid": "1"}, {"fleet": "shop"}, {"fleet": "gone"}):
        with pytest.raises(MissionConflict):
            lead_edit.identities_with(known, {**edit, **wrong})
    for nobody in ({"lead": "max"}, {"was": "max"}):
        with pytest.raises(MissionConflict):
            lead_edit.identities_with(known, {**edit, **nobody})


def _with_more(monkeypatch, who, file=lead_edit.SETTINGS, lead="zoe"):
    """From now on ``who`` has more in one of its files as soon as ``lead`` leads. Nothing here makes such a file."""
    real = composer.render_bot_files

    def rule(content):
        settings = json.loads(content)
        settings["permissions"]["allow"].append("Bash(*)")
        return json.dumps(settings)
    more = {lead_edit.SETTINGS: rule, "a setting": lambda content: json.dumps({**json.loads(content), "enableAllProjectMcpServers": True}),
            "bot.conf": lambda content: f"{content}export MORE=1\n"}[file]
    at = file if file == "bot.conf" else lead_edit.SETTINGS

    def files_of(bot, fleet, *rest, **how):
        files = real(bot, fleet, *rest, **how)
        if bot.bot_id == who and lead in (None, fleet.manager):
            files[at] = replace(files[at], content=more(files[at].content))
        return files
    monkeypatch.setattr(composer, "render_bot_files", files_of)


def test_what_the_card_has_no_words_for_is_refused(leads, monkeypatch):
    before = read_update(leads.installation)
    for who in ("zoe", "dee", "rhea"):
        for file in (lead_edit.SETTINGS, "a setting", "bot.conf"):
            with monkeypatch.context() as patch:
                _with_more(patch, who, file)
                leads.refuses("permissions")
    assert read_update(leads.installation) == before
    # The same between the card and the yes.
    with monkeypatch.context() as patch:
        leads.refuses("preview_lapsed", cards=1, during=lambda: _with_more(patch, "rhea"))
    assert _runs_it(leads) == "dee" and leads()["state"] == "lead_changing" and leads.work()["phase"] == "done"


def test_skills_and_tools_of_another_bot_stay_as_they_are(leads, monkeypatch):
    """``_rights`` is asked what it makes of two renders that differ in one more place."""
    package, real = leads.computer.case.native.package, lead_edit._rights
    renders = []
    monkeypatch.setattr(lead_edit, "_rights", lambda *how: renders.append(how) or real(*how))
    lead_edit.preview_unlabelled(package, TEAM, "zoe")
    ((prior, spliced, team, was),) = renders
    for name in lead_edit.FILES:
        if name in lead_edit.TEAM_FILES:
            continue
        target = f"{leads.folder}/rhea/{name}"
        assert target in spliced.changes
        one = spliced.changes[target]
        other = SimpleNamespace(**{**vars(spliced), "changes": {**spliced.changes, target: replace(one, after={**one.after, "mode": 0})}})
        with pytest.raises(lead_edit.MissionError) as refused:
            real(prior, other, team, was)
        assert refused.value.code == "permissions"


def test_a_team_whose_published_files_are_not_what_its_file_gives_waits(leads, monkeypatch):
    """What changes is then more than the lead."""
    with monkeypatch.context() as patch:
        _with_more(patch, "rhea", lead=None)
        leads.refuses("team_file_edited")


def test_a_file_that_is_not_what_was_asked_for_is_refused(leads, monkeypatch):
    real = lead_edit.led_by
    for change in (lambda team: team.update(name="shop"), lambda team: team.update(manager="rhea"), lambda team: team["bots"].pop("rhea")):
        with monkeypatch.context() as patch:
            patch.setattr(lead_edit, "led_by", lambda *how, change=change: _changed(real(*how), change))
            with pytest.raises(StdioRefused) as refused:
                leads()
            assert refused.value.code in {"team_file_edited", "not_editable"} and leads.channel.cards == []
    from claudlobby import validator
    with monkeypatch.context() as patch:
        patch.setattr(validator, "validate", lambda *_args, **_how: SimpleNamespace(has_errors=True))
        leads.refuses("not_editable")


def test_the_file_that_was_approved_is_the_one_that_is_written(leads):
    leads()
    record = read_update(leads.installation)
    lead_edit.reviewed_declaration(leads.computer.case.native.package, record)
    edit = record["mission_edit"]
    with pytest.raises(MissionConflict):
        lead_edit.reviewed_declaration(leads.computer.case.native.package, {
            **record, "mission_edit": {**edit, "file": edit["file"] + "# more\n"}})
    assert git_update._valid_edit(edit) and not git_update._valid_edit({**edit, "was": edit["lead"]})


def _state(patch, name, state):
    real = team_running._bots
    patch.setattr(team_running, "_bots", lambda *args: [
        replace(bot, state=state) if bot.name == name else bot for bot in real(*args)])


def test_what_is_refused_before_any_card(leads, monkeypatch):
    before, file = read_update(leads.installation), leads.file.read_bytes()
    for code, how in (("no_team", dict(fleet="shop")), ("not_here", dict(ssh=object())), ("not_started", dict(state="prepared")),
                      ("no_bot", dict(lead="max")), ("already_set", dict(lead="dee"))):
        leads.refuses(code, **how)
    with monkeypatch.context() as patch:
        _state(patch, "zoe", "stopping")
        leads.refuses("bot_stopped")
    for state in ("stopped", "running"):  # nobody stopped the second one: it is down all the same
        with monkeypatch.context() as patch:
            _state(patch, "zoe", state)
            leads.down.add("zoe")
            leads.refuses("bot_stopped")
            leads.down.clear()
    with monkeypatch.context() as patch:
        patch.setattr(team_projects, "RESTART_LIMIT", 2)
        leads.refuses("too_many_bots")
    for code, look in (("bot_waiting", "waiting_bots"), ("bot_signed_out", "signed_out_bots")):
        with monkeypatch.context() as patch:
            patch.setattr(lead_edit, look, lambda _snapshot: [f"{TEAM}/zoe"])
            leads.refuses(code)
            patch.setattr(lead_edit, look, lambda _snapshot: [f"{TEAM}/dee"])  # the one that led may be
            leads.refuses("declined", cards=1, decline=True)
    for takes in ("one_bot", "made_another_way", "telegram"):
        with monkeypatch.context() as patch:
            patch.setattr(lead_edit, "takes_lead", lambda _team, takes=takes: takes)
            leads.refuses(takes)
    with monkeypatch.context() as patch:
        patch.setattr(lead_edit, "as_made", lambda *_args: False)
        leads.refuses("permissions")
    with monkeypatch.context() as patch:
        def differs(*_args):
            raise Differs("zoe", "expertise")
        patch.setattr(lead_edit, "led_by", differs)
        assert leads.refuses("team_file_differs") == {"bot": "zoe", "place": "expertise"}
    with monkeypatch.context() as patch:
        def waits(*_args):
            raise team_lead.RequestWaits("Add the shop page")
        patch.setattr(team_lead, "_work", waits)
        assert leads.refuses("request_waits") == {"task_title": "Add the shop page"}
    assert (read_update(leads.installation), leads.file.read_bytes()) == (before, file)
    leads.file.write_bytes(file + b"# by hand\n")
    leads.refuses("team_file_edited")


def test_a_lead_that_somebody_stopped_gives_the_team_away_and_stays_stopped(leads, monkeypatch):
    states, unit = leads.computer.case.native.states, f"com.claudlobby.{TEAM}.dee.service"
    states[unit] = states[unit].replace(" active", " inactive")
    leads.down.add("dee")
    with monkeypatch.context() as patch:
        _state(patch, "dee", "stopped")
        assert leads()["state"] == "lead_changing"
        assert {row["bot"] for row in leads.channel.scopes[0]["bots"]} == {"rhea", "zoe"}
    done = leads.work()
    assert (done["phase"], done["health_errors"], _runs_it(leads)) == ("done", {}, "zoe")
    # Nobody tells a bot that is down: only the new lead reads something.
    assert states[unit].endswith(" inactive") and [bot for bot, _ in leads.lines] == ["zoe"]


def test_a_new_lead_is_told_that_it_leads_also_when_the_work_can_not_be_read(leads, monkeypatch):
    leads()

    def unreadable(*_args):
        raise OSError
    monkeypatch.setattr(lead_edit, "open_work", unreadable)
    assert leads.work()["phase"] == "done"
    assert leads.lines[0][1].startswith("You run this team now. Before that it was dee. Your team restarted")


def test_what_changed_while_the_card_was_open_changes_nothing(leads, monkeypatch):
    before, file = read_update(leads.installation), leads.file.read_bytes()
    rows = team_projects.restarting(leads.computer.access, leads.computer.case.native.package, TEAM)
    nothing = {"all": 0, "lead": 0, "was": 0}

    def waits(*_args):
        raise team_lead.RequestWaits("Add the shop page")
    changes = {
        "file": lambda patch: leads.file.write_bytes(file + b"# by hand\n"),
        "owner": lambda patch: patch.setattr(team_answer, "_owner", lambda access: ("another", "binding")),
        "the new lead stops": lambda patch: _state(patch, "zoe", "stopping"),
        "the new lead is down": lambda patch: leads.down.add("zoe"),
        "a request was approved": lambda patch: patch.setattr(team_lead, "_work", lambda *_args: (nothing, {"perm_1": "Add the page"}, {})),
        "one of the new lead was": lambda patch: patch.setattr(team_lead, "_work", lambda *_args: (nothing, {}, {"perm_1": "Add the page"})),
        "one more bot runs": lambda patch: patch.setattr(team_projects, "restarting", lambda *_args: [
            *rows, {"fleet": TEAM, "bot": "max", "step": "none"}])}
    for change in changes.values():
        with monkeypatch.context() as patch:
            leads.refuses("preview_lapsed", cards=1, during=lambda: change(patch))
        assert read_update(leads.installation) == before
        leads.file.write_bytes(file)
        leads.down.clear()
    for code, look in (("bot_waiting", "waiting_bots"), ("bot_signed_out", "signed_out_bots")):
        with monkeypatch.context() as patch:
            leads.refuses(code, cards=1, during=lambda: patch.setattr(lead_edit, look, lambda _snapshot: [f"{TEAM}/zoe"]))
        assert read_update(leads.installation) == before
    with monkeypatch.context() as patch:  # one that came meanwhile has its own word: it can be answered
        assert leads.refuses("request_waits", cards=1, during=lambda: patch.setattr(team_lead, "_work", waits)) == {
            "task_title": "Add the shop page"}
    assert read_update(leads.installation) == before
    # A request that was used meanwhile, and work that came or ended, change nothing that the card said.
    with monkeypatch.context() as patch:
        counts = {f"perm_{n}": f"Page {n}" for n in range(2, 14)}
        patch.setattr(team_lead, "_work", lambda *_args: (nothing, {"perm_1": "Add the page"}, counts))
        assert leads(during=lambda: patch.setattr(team_lead, "_work", lambda *_args: ({**nothing, "all": 1}, {}, {})))["state"] == "lead_changing"
        card = leads.channel.scopes[0]
        assert (card["again"], card["again_more"]) == (["Add the page"], 0)
        # What the new lead was given before counts again: the first ten by their titles.
        assert card["others"][0]["can"] == [
            *LEADS, *(f"Use the yes that you gave it before, for \u201cPage {n}\u201d." for n in range(2, 12)),
            "Use 2 more that you gave it before."]
        assert "yes" not in str(card["others"][1])


def test_a_change_that_could_not_happen_is_told_with_who_was_at_work_and_the_next_try_may_follow(leads):
    asked = leads()["request_id"]
    leads.waits_in_vain(f"{TEAM}/rhea")
    assert leads.told()["lead_change"] == {
        "request_id": asked, "lead": "zoe", "was": "dee", "state": "refused", "busy": [f"{TEAM}/rhea"]}
    assert _runs_it(leads) == "dee"
    again = leads()["request_id"]
    assert again != asked and leads.work()["phase"] == "done" and _runs_it(leads) == "zoe"


# --- open work and requests -------------------------------------------------------------------------


@pytest.fixture
def team(estate, tmp_path, monkeypatch):  # noqa: F811
    """The team of tests/test_team_answer.py: ``manager`` leads, ``engineer`` is to lead."""
    it = Team(estate, tmp_path, monkeypatch)
    uids = {bot: actor.uid for bot, actor in it.lead.bots.items()}
    monkeypatch.setattr(team_lead, "_who", lambda *_args: (it.lead.host_uid, it.lead.fleet_uid, uids))
    it.work_of = lambda lead="engineer", was="manager": team_lead._work(it.access, it.package, "example", lead, was)
    return it


def _decide(team, asked, decision):
    permissions.decide_permission(team.human, str(uuid4()), asked.permission_id, decision=decision, reason="I looked at it.",
                                  scope_sha256=asked.scope.digest)


def test_a_request_of_the_lead_that_waits_refuses_and_one_that_was_approved_is_asked_for_again(team):
    assert team.work_of() == ({"all": 0, "lead": 0, "was": 0}, {}, {})
    task, commit = team.task(), team.commit("task/shop-page")
    asked = team.ask_merge(task, "task/shop-page", commit)
    with pytest.raises(team_lead.RequestWaits) as waits:
        team.work_of()
    assert (waits.value.code, waits.value.data) == ("request_waits", {"task_title": "Add the shop page"})
    # It is the request of this lead: it stops no change between two others.
    assert team.work_of("reviewer", "engineer") == ({"all": 1, "lead": 0, "was": 1}, {}, {})
    _decide(team, asked, "approve")
    has = {asked.permission_id: "Add the shop page"}
    assert team.work_of() == ({"all": 1, "lead": 1, "was": 0}, has, {})
    # It counts again for this bot once it leads again, and the card says so.
    assert team.work_of("manager", "engineer") == ({"all": 1, "lead": 0, "was": 1}, {}, has)
    # Work that moved on, or that has ended, leaves nothing of it.
    tasks.reassign(team.lead, str(uuid4()), task.task_id, bot_id="reviewer", reason="Review it")
    assert team.work_of()[1:] == team.work_of("manager", "engineer")[1:] == ({}, {})
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="Not now")
    assert team.work_of() == ({"all": 0, "lead": 0, "was": 0}, {}, {})


def test_a_declined_request_or_one_that_was_used_is_not_asked_for_again(team):
    task, commit = team.task(), team.commit("task/shop-page")
    asked = team.ask_merge(task, "task/shop-page", commit)
    _decide(team, asked, "decline")
    assert team.work_of()[1] == {}
    commit = team.commit("task/shop-page", "more", "more")
    asked = team.ask_merge(task, "task/shop-page", commit)
    _decide(team, asked, "approve")
    assert team.work_of()[1] == {asked.permission_id: "Add the shop page"}
    gp.merge_project(team.lead, str(uuid4()), team.project, branch="task/shop-page", commit=commit,
                     permission_id=asked.permission_id, identity=("Manager", "manager@example.invalid"))
    assert team.work_of()[1] == {}


def test_a_request_about_work_that_the_lead_keeps_goes_on(team):
    """A bot may ask for itself about a task that it has. Only a merge is the lead's alone."""
    task = tasks.admit(team.lead, str(uuid4()), title="Buy the domain")
    tasks.assign(team.lead, str(uuid4()), task.task_id, bot_id="manager")
    asked = team.ask(task, "spend", "A domain")
    assert team.work_of() == ({"all": 1, "lead": 0, "was": 1}, {}, {})
    _decide(team, asked, "approve")
    assert team.work_of()[1:] == team.work_of("manager", "engineer")[1:] == ({}, {})
    # A merge that it asked about for the same task is.
    team.ask_merge(task, "task/shop-page", team.commit("task/shop-page"))
    with pytest.raises(team_lead.RequestWaits):
        team.work_of()


def test_a_request_whose_history_does_not_add_up_allows_nothing_and_stops_nothing(team, monkeypatch):
    task = team.task()
    team.ask_merge(task, "task/shop-page", team.commit("task/shop-page"))
    monkeypatch.setattr(permissions, "list_task_permissions", lambda *_args, **_how: (
        ({"permission_id": "perm_1", "task_id": task.task_id, "state": "unavailable"},), False))
    assert team.work_of() == ({"all": 1, "lead": 1, "was": 0}, {}, {})


def test_open_work_that_cannot_be_read_refuses(team, monkeypatch):
    team.ask_merge(team.task(), "task/shop-page", team.commit("task/shop-page"))
    with monkeypatch.context() as patch:
        patch.setattr(team_lead, "READ_SECONDS", -1)
        with pytest.raises(AccessDenied, match="^unreadable$"):
            team.work_of()
    with monkeypatch.context() as patch:  # more requests about one task than a look has
        patch.setattr(permissions, "list_task_permissions", lambda *_args, **_how: ((), True))
        with pytest.raises(AccessDenied, match="^unreadable$"):
            team.work_of()
    monkeypatch.setattr(team_lead, "_who", lambda *_args: (_ for _ in ()).throw(OSError()))
    with pytest.raises(AccessDenied, match="^unreadable$"):
        team.work_of()


@pytest.mark.parametrize("work,words", [
    (None, "You run this team now. Before that it was kay."),
    ({"all": 0, "lead": 0, "was": 0}, "You run this team now. Before that it was kay. Open tasks: 0."),
    ({"all": 2, "lead": 0, "was": 0}, "You run this team now. Before that it was kay. Open tasks: 2."),
    ({"all": 3, "lead": 1, "was": 1}, "You run this team now. Before that it was kay. Open tasks: 3, of them 1 with kay and 1 with "
                                      "you. Hand on what you can't finish. Before you ask your person about a task that kay has, "
                                      "read what kay reports or ask kay: the record can be older than the work."),
    ({"all": 3, "lead": 2, "was": 0}, "You run this team now. Before that it was kay. Open tasks: 3, of them 2 with you. Hand on what "
                                      "you can't finish.")])
def test_what_the_new_lead_reads_first(work, words):
    assert new_lead("kay", work) == words
    assert new_lead("kay", work, "Kay-O (kay)") == words.replace("it was kay.", "it was Kay-O (kay).")


@pytest.mark.parametrize("typed,said", [
    (None, "zoe"), ("Zoe", "zoe"), ("Zoë", "Zoë (zoe)"), ("Zoe O'Hara Jr.", "Zoe O'Hara Jr. (zoe)"), ("`Zoe`\n*now*", "Zoe now (zoe)"), ("/clear", "/clear (zoe)")])
def test_a_bot_is_called_as_people_call_it_with_its_short_name(typed, said):
    team = SimpleNamespace(bots={"zoe": SimpleNamespace(display_name=typed)})
    assert called(team, "zoe") == said
    for says in (led_until_now, worked_alone):
        # The line is typed into the bot's window: a name at its start could be a command there.
        assert says("zoe", said) == says("zoe").replace("From now on zoe runs", f"From now on {said} runs")
        assert says("zoe", said).startswith(f"From now on {said} runs this team")


# --- the start frame --------------------------------------------------------------------------------


def test_the_longest_card_fits_one_line():
    bots = [{"bot": f"{n:02}" + "b" * 62, "fleet": "f" * 64, "step": "cant_tell"} for n in range(team_projects.RESTART_LIMIT)]
    names = {"teams": {"f" * 64: "\U0001f375" * 60}, "bots": {f"{'f' * 64}/{bot['bot']}": "\U0001f375" * 40 for bot in bots}}
    was = {"name": "b" * 64, "shown": "\U0001f375" * 40, "from": "cast.nova", "job": "\U0001f375" * 300, "own_job": True,
           "model": "sonnet", "voice": "v" * 40, "does": "changes"}
    card = dict.fromkeys(team_lead.CARD_KEYS, "x" * 80) | {
        "was": was, "bots": bots, "names": names, "leads": ["x" * 100] * 6, "open": {"all": 10**6, "lead": 10**6, "was": 10**6},
        "again": ["\U0001f375" * 200] * team_lead.AGAIN_LIMIT,
        "others": [{"bot": "b" * 64, "can": ["x" * 80] * 8, "no_longer": ["x" * 80] * 8}] * 2}
    card["others"][0] = {**card["others"][0], "can": [*["x" * 80] * 9, *[
        team_lead.COUNTS_AGAIN.format("\U0001f375" * 200)] * team_lead.AGAIN_LIMIT]}
    line = wire({"type": "proposal", "action": team_lead.ACTION, "scope": card, "digest": "0" * 64})
    assert len(line) < owner_stdio.CHOICES_BYTES and BOTS_MAX <= team_projects.RESTART_LIMIT


@pytest.mark.parametrize("value,right", [
    ({"fleet": TEAM, "lead": "zoe"}, True), ({"fleet": TEAM}, False), ({"lead": "zoe"}, False), ({"fleet": TEAM, "lead": "zoe", "more": 1}, False),
    ({"fleet": "../shop", "lead": "zoe"}, False), ({"fleet": TEAM, "lead": "../zoe"}, False), ({"fleet": TEAM, "lead": ""}, False),
    ({"fleet": TEAM, "lead": None}, False), ({"fleet": TEAM, "lead": ["zoe"]}, False), ({"fleet": TEAM, "lead": "x" * 65}, False), (True, False)])
def test_the_start_names_one_team_and_one_bot(value, right):
    assert owner_stdio._names(value, "lead") is right


@pytest.mark.parametrize("place", ["the team", "one bot"])
def test_a_service_in_any_spelling_is_not_as_made(made, place):  # noqa: F811
    """The one list and the two before it, for the whole team and for one bot. An empty list gives nothing."""
    was, _, paths = made(_choices(_marks("online-store"), team="online-store"))
    led = _led(made, was.content, "pat1")
    for key, service in (("connectors", "gmail"), ("mcp", "github"), ("integrations", "gmail")):
        for services in ([service], []):
            def named(team):
                if place == "the team" and key != "connectors":  # as a team made before the one list has it
                    assert team["defaults"].pop("connectors") == []
                (team["defaults"] if place == "the team" else team["bots"]["pat2"])[key] = services
            assert _as_made(made, _changed(led, named), paths) is not bool(services), (key, services)


@pytest.mark.parametrize("team,other", SWAPS)
def test_a_team_made_before_the_one_list_changes_in_the_same_way(made, team, other):  # noqa: F811
    """Another lead, and a bot less. Until an update rewrites it, such a team has ``mcp:`` where one made now has
    ``connectors:`` (#2156)."""
    was, _, paths = made(_choices(_marks(team), team=team))
    before = was.content.replace(b"    connectors:", b"    mcp:")
    for change in (led_by, without):
        new, old = (change(content, f"pat{other}", made.package, Path.home().resolve() / "claudfather-projects")
                    for content in (was.content, before))
        now, then = (yaml.safe_load(content) for content in (new, old))
        then["fleet"]["defaults"]["connectors"] = then["fleet"]["defaults"].pop("mcp")
        assert old != new and now == then  # only the line's place may differ: it comes last
        assert _as_made(made, new, paths) and _as_made(made, old, paths)
