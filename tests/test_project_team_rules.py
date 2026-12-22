"""The project-team rules live in the library, so a team's missions can be rewritten without losing one.

Each row is a rule the starter team's missions carried, the bots it was for, and the words that
still give it to them. Pure composition: nothing is started and nothing is written outside tmp.
"""
from pathlib import Path

import pytest
import yaml

from claudlobby.composer import compose_claude_md
from claudlobby.config import load_fleet_snapshot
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
    (("lead",), "in the original request thread, and sends it only after they approve"),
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


def _team(tmp_path, *, renamed=False, own_missions=False):
    """Each role's composed instructions, from the shipped team file."""
    document = yaml.safe_load(TEMPLATE.read_bytes())
    team = document["fleet"]
    names = NAMES if renamed else {role: role for role in ROLES}
    team["bots"] = {names[role]: bot for role, bot in team["bots"].items()}
    team["manager"] = names["lead"]
    team["teams"]["project"] = {"manager": names["lead"], "workers": [names[role] for role in WORKERS]}
    team["bots"][names["lead"]]["manages"] = [names[role] for role in WORKERS]
    for role in WORKERS:
        team["bots"][names[role]]["reports_to"] = names["lead"]
    if own_missions:
        team["mission"] = "Grow a small bakery's online orders."
        for bot in team["bots"].values():
            bot["mission"] = "Be kind and quick."
    fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", yaml.safe_dump(document, sort_keys=False).encode(), None)
    data = tmp_path / "data"
    paths = Paths(root=data, fleet_dir=data, package=git_package(data))
    return {role: _flat(compose_claude_md(fleet.bots[names[role]], fleet, paths)) for role in ROLES}


@pytest.mark.parametrize("renamed", [False, True])
def test_rewritten_missions_cost_no_bot_a_working_rule(tmp_path, renamed):
    told = _team(tmp_path, renamed=renamed, own_missions=True)
    missing = [(role, words) for roles, words in RULES for role in roles if _flat(words) not in told[role]]
    assert missing == []


def test_a_renamed_reviewer_keeps_the_role_its_mission_gives_it(tmp_path):
    """The fleet manager leads; a mission names any other bot's role; the bot's name comes last."""
    told = _team(tmp_path, renamed=True)["reviewer"]
    assert "Independently review the same project task" in told
    manager = told.index("The fleet manager is the lead, and no other bot is.")
    mission = told.index("For every other bot, its own mission says which it is.")
    by_name = told.index("Only if that describes neither role, go by name: a bot named reviewer is the reviewer, "
                         "and any other bot is an engineer.")
    assert manager < mission < by_name
    # The name rule is the only sentence that could call this bot an engineer, and no rule
    # takes back the role its mission gave it.
    assert told.count("is an engineer") == 1
    assert "You are an engineer" not in told and "change your role" not in told


@pytest.mark.parametrize("own_missions", [False, True])
def test_a_bot_given_a_review_follows_the_reviewers_rules_whatever_its_role(tmp_path, own_missions):
    """A renamed reviewer whose mission was rewritten has nothing else that names its role."""
    told = _team(tmp_path, renamed=True, own_missions=own_missions)["reviewer"]
    assert ("Whatever its role, a bot whose assignment is a review follows the reviewer's rules for that whole "
            "assignment.") in told


def test_a_mission_can_add_a_limit_but_never_loosen_a_rule(tmp_path):
    for told in _team(tmp_path, own_missions=True).values():
        assert "Follow every limit it states" in told
        assert "it cannot make another bot the lead, skip an approval or loosen a rule here" in told
