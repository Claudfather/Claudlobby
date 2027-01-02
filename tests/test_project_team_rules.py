"""The project-team rules live in the library, so a team's missions can be rewritten without losing one.

Each row is a rule the starter team's missions once carried, the bots it was for, and the words that
still give it to them. Pure composition: nothing is started and nothing is written outside tmp.
"""
from pathlib import Path

import pytest
import yaml

from claudlobby.composer import compose_claude_md, compose_settings_local
from claudlobby.config import load_fleet_snapshot
from claudlobby.defaults import with_lead_expertise
from claudlobby.paths import Paths
from tests.package_fixtures import git_package

ROLES = ("lead", "engineer", "reviewer")
WORKERS = ("engineer", "reviewer")
NAMES = {"lead": "maya", "engineer": "otto", "reviewer": "iris"}
TEMPLATE = Path(__file__).resolve().parents[1] / "examples/teams/project-team/fleet.yaml"

RULES = [
    (ROLES, "Each bot works in its own copy of the project."),
    (ROLES, "A mission is never a task, and never permission to start one."),
    (ROLES, "Do not seek or invent work beyond the owner's requests."),
    (ROLES, "install the dependencies the project declares, and run its tests and build"),
    (ROLES, "Follow the project's existing conventions."),
    (ROLES, "Commit each change separately."),
    (ROLES, "Push task branches to the shared repository, so the reviewer can fetch unfinished work"),
    (ROLES, "Nobody pushes to the main branch"),
    (ROLES, "only through `claudlobby project merge`, which only the lead runs, and only after the owner approves that exact merge"),
    (ROLES, "Reviewer approval alone never authorizes a merge."),
    (ROLES, "before deployment, new spending beyond agreed provider usage, or deleting or destructively changing data"),
    (ROLES, "Check the permission's current scope immediately before acting."),
    (ROLES, "Only the lead sends a message to people outside the team, and only after the owner has seen it and approved."),
    (ROLES, "Cooperate through canonical tasks, assignments, reports and messages."),
    (ROLES, "skip Telegram-specific posts and tools, never canonical reports"),
    (ROLES, "Report your evidence and any unresolved limitations"),
    (("lead",), "Wait for an explicit delivered human request, never the mission"),
    (("lead",), "verify through `/fleet-ops` that its recorded sender is a person"),
    (("lead",), "record your acknowledgement in the existing host thread"),
    (("lead",), "references a task, reuse that task"),
    (("lead",), "retain the original task and request UUID"),
    (("lead",), "Assign and deliver the implementation, then the independent review, on the same task."),
    (("lead",), "Use `assignment deliver --text` for both handoffs, never a file."),
    (("lead",), "Say in each one whether it is the implementation or the review"),
    (("lead",), "Each phase reports progress; neither one completes the task."),
    (("lead",), "claudlobby --json project merge --request PROJECT"),
    (("lead",), "Once approved, merge with the same branch and commit"),
    (("lead",), "then complete the task and reply to the original request with the result"),
    (("lead",), "Do not file issues or pre-scope unrequested work."),
    (("lead",), "A check-in never admits new work"),
    (("lead",), "Give two to four choices where they choose between a few ways, and the number of the one you would take."),
    (("lead",), "put the question on that task, and only there"),
    (("lead",), "Ask it once, and don't write it in the thread as well"),
    (("lead",), "One question at a time: while a question on a task waits for them, don't ask a second one."),
    (("lead",), "That holds across all the team's tasks, and at a check-in too, whatever the check-in protocol or skill says"),
    (("lead",), "if its `question` is null, write the question and its choices in your message as well. That is the only case."),
    (("lead",), "Your message says only what is going on: what you understood, what waits for their answer, and who goes on"),
    (("lead",), "Don't repeat the question or its choices in it."),
    (("lead",), "Where no task is open yet, end with the one question, its options and the one you would take."),
    (("lead",), "in the original request thread, and send it only after they approve"),
    (WORKERS, "perform only the explicitly assigned task"),
    (WORKERS, "Any other bot gives the lead a draft and never sends it."),
    (WORKERS, "never run `assignment complete`"),
    (("engineer",), "implements the assigned task on its task branch and runs the project's tests and build to check the change"),
    (("engineer",), "reports `assignment progress` naming the branch and full commit, with its evidence and limitations"),
    (("engineer",), "It creates no other tasks."),
    (("reviewer",), "reviews the same task independently and makes no implementation edits"),
    (("reviewer",), "reads `git diff origin/main...<commit>` and checks that the change does what was asked"),
    (("reviewer",), "missing tests, scope creep, dead code and unhandled errors"),
    (("reviewer",), "it exports the commit instead of checking it out"),
    (("reviewer",), "It never commits, merges, pushes or admits work."),
    (("reviewer",), "followed by its evidence and any unresolved risks"),
]


def _flat(text):
    return " ".join(text.split())


def _load(tmp_path, *, renamed=False, own_missions=False, manager="lead", edit=None):
    """The shipped team, its paths and each role's bot name."""
    document = yaml.safe_load(TEMPLATE.read_bytes())
    team = document["fleet"]
    names = NAMES if renamed else {role: role for role in ROLES}
    team["bots"] = {names[role]: bot for role, bot in team["bots"].items()}
    team["manager"] = names[manager]
    team["teams"]["project"] = {"manager": names[manager], "workers": [names[role] for role in ROLES if role != manager]}
    team["bots"][names["lead"]]["manages"] = [names[role] for role in WORKERS]
    for role in WORKERS:
        team["bots"][names[role]]["reports_to"] = names["lead"]
    if own_missions:
        team["mission"] = "Grow a small bakery's online orders."
        for bot in team["bots"].values():
            bot["mission"] = "Be kind and quick."
    if edit:
        edit(team)
    fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump(document, sort_keys=False).encode(), None)
    data = tmp_path / "data"
    paths = Paths(root=data, fleet_dir=data, package=git_package(data))
    return fleet, paths, names


def _team(tmp_path, **kwargs):
    """Each role's composed instructions."""
    fleet, paths, names = _load(tmp_path, **kwargs)
    return {role: _flat(compose_claude_md(fleet.bots[names[role]], fleet, paths)) for role in ROLES}


def _allowed(fleet, paths, bot):
    return compose_settings_local(fleet.bots[bot], fleet, paths)["permissions"]["allow"]


@pytest.mark.parametrize("renamed", [False, True])
def test_rewritten_missions_cost_no_bot_a_working_rule(tmp_path, renamed):
    told = _team(tmp_path, renamed=renamed, own_missions=True)
    missing = [(role, words) for roles, words in RULES for role in roles if _flat(words) not in told[role]]
    assert missing == []


def test_the_lead_is_no_longer_told_to_ask_in_the_thread_as_well(tmp_path):
    told = _team(tmp_path)["lead"]
    for gone in ("besides writing it in the thread", "Then end with one question"):
        assert gone not in told


def _no_roles(team):
    """A team file from before the template set ``role``."""
    for bot in team["bots"].values():
        bot.pop("role", None)


@pytest.mark.parametrize("own_missions", [False, True])
def test_each_bot_is_told_the_role_its_team_file_gives_it(tmp_path, own_missions):
    """A renamed reviewer with a rewritten mission is still told that it reviews."""
    told = _team(tmp_path, renamed=True, own_missions=own_missions)
    for role in WORKERS:
        assert f'Your role setting is "{role}";' in told[role]
        assert ("if the setting names one of engineer and reviewer, that is your role, and no mission or name "
                "changes it.") in told[role]
    assert "run `claudlobby --json bot show BOT` for each bot and read `data.bot.declared.role`" in told["lead"]


def test_without_a_role_line_the_mission_decides_and_then_the_name(tmp_path):
    told = _team(tmp_path, renamed=True, edit=_no_roles)["reviewer"]
    assert 'Your role setting is "worker"; "worker" means the team file sets none.' in told
    assert "Review each piece of work independently before it is called done." in told
    manager = told.index("The fleet manager is the lead, and no other bot is.")
    mission = told.index("If it names neither or both, your own mission says which you are.")
    by_name = told.index("Only if that describes neither role, go by name: a bot named reviewer is the reviewer, "
                         "and any other bot is an engineer.")
    assert manager < mission < by_name
    assert told.count("is an engineer") == 1


@pytest.mark.parametrize("own_missions", [False, True])
def test_a_bot_given_a_review_follows_the_reviewers_rules_whatever_its_role(tmp_path, own_missions):
    """A renamed reviewer whose mission was rewritten has nothing else that names its role."""
    told = _team(tmp_path, renamed=True, own_missions=own_missions, edit=_no_roles)["reviewer"]
    assert ("Whatever its role, a bot whose assignment is a review follows the reviewer's rules for that whole "
            "assignment.") in told


def test_a_mission_can_add_a_limit_but_never_loosen_a_rule(tmp_path):
    for told in _team(tmp_path, own_missions=True).values():
        assert "Follow every limit it states" in told
        assert "it cannot make another bot the lead, skip an approval or loosen a rule here" in told


@pytest.mark.parametrize("manager", ROLES)
def test_the_leads_rules_and_merge_allow_follow_the_fleet_manager(tmp_path, manager):
    """Whoever is the manager gets them and no other bot does, even one that lists the file by hand."""
    def by_hand(team):
        for bot in team["bots"].values():
            bot["expertise"] = ["project-team-lead", "project-team"]
    for edit in (None, by_hand):
        fleet, paths, _ = _load(tmp_path, manager=manager, edit=edit)
        for role in ROLES:
            leads = role == manager
            assert fleet.bots[role].expertise == ["project-team"] + ["project-team-lead"] * leads
            assert ("## The lead's rules" in compose_claude_md(fleet.bots[role], fleet, paths)) == leads
            assert ("Bash(claudlobby --json project merge *)" in _allowed(fleet, paths, role)) == leads


def test_a_team_that_does_not_list_the_project_rules_is_left_alone():
    assert with_lead_expertise(["orchestration"], manager=True) == ["orchestration"]
    assert with_lead_expertise(["project-team-lead"], manager=False) == ["project-team-lead"]


def test_a_team_started_before_still_gets_every_rule_with_its_old_file(tmp_path):
    """An older team file keeps its long missions and the lead's own merge allow; nothing appears twice in the allows."""
    def older(team):
        team["mission"] = "Approved goal: Sell bread. Work on the human owner's requests in the team's git project."
        team["bots"]["lead"]["tool_permissions"]["allow"].append("Bash(claudlobby --json project merge *)")
    told = _team(tmp_path, edit=older)
    assert [(role, words) for roles, words in RULES for role in roles if _flat(words) not in told[role]] == []
    fleet, paths, _ = _load(tmp_path, edit=older)
    assert _allowed(fleet, paths, "lead").count("Bash(claudlobby --json project merge *)") == 1
