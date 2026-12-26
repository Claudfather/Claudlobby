"""The project run's exact key sets, against the one fixture every side shares (tests/fixtures/team-projects-keys.json).

The website keeps a copy of the same JSON and tests it against its own code; the two copies are kept equal by
hand, so a key changed on one side only fails on that side.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import git_update, projects_edit
from claudlobby.commands import host_owner_setup, owner_stdio
from claudlobby.config import PROJECT_NAME_RE
from claudlobby.plane import owner_setup, projects_read, team_projects
from tests.test_projects_read import Computer, local_entry, shared
from tests.test_team_projects import Plan, _applied, home  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests/fixtures/team-projects-keys.json").read_text())
SOURCES = "".join((ROOT / path).read_text() for path in (
    "claudlobby/plane/team_projects.py", "claudlobby/projects_edit.py", "claudlobby/commands/host_owner_setup.py",
    "claudlobby/plane/team_start.py", "claudlobby/plane/team_answer.py", "claudlobby/commands/owner_stdio.py",
    "claudlobby/commands/owner_setup_consent.py", "claudlobby/plane/owner_access.py"))


def test_the_start_intent_keys():
    start = FIXTURE["start"]
    assert tuple(start["intents"]) == owner_stdio.PROJECT_INTENTS and set(start["intents"]) == set(team_projects.INTENTS)
    keys = start["frame"]["keys"]
    assert keys == sorted(keys) and start["frame"]["key"] == start["prelude"]["key"] == "project"
    for intent in start["intents"]:
        assert owner_stdio._project_intent({"intent": intent, "fleet": "web-app", "name": "notes"})
    assert not owner_stdio._project_intent({"intent": "add_project", "fleet": "web-app"})
    assert not owner_stdio._project_intent({"intent": "add_project", "fleet": "web-app", "name": "notes", "x": 1})
    assert not owner_stdio._project_intent({"intent": "rename_project", "fleet": "web-app", "name": "notes"})
    assert start["fleet"] == "^" + owner_stdio._FLEET.pattern + "$" == "^" + team_projects._FLEET.pattern + "$"
    names = ["a", "a" * 40, "a" * 41, "notes-2", "Notes", "2notes", "no_tes", "-a", ""]
    assert [re.fullmatch(start["name"], name) is not None for name in names] == [
        PROJECT_NAME_RE.fullmatch(name) is not None for name in names]
    script = (ROOT / "claudlobby/preinstall/owner-guide-v1.sh").read_text()
    prelude = start["prelude"]
    assert prelude["value"] is True and f'value["{prelude["key"]}"] is not True' in script
    assert all(f'"{other}" in value' in script for other in prelude["exclusiveWith"])
    assert prelude["intentFirst"] is True


def test_the_page_request_keys():
    request = FIXTURE["page_request"]
    assert request["keys"] == sorted(request["keys"])
    assert set(request["keys"]) == set(FIXTURE["start"]["frame"]["keys"]) | {"run", "type", "version"}


@pytest.mark.parametrize("intent", FIXTURE["start"]["intents"])
def test_the_card_keys(tmp_path, monkeypatch, intent, home):  # noqa: F811
    card = FIXTURE["card"]
    assert card["actions"][intent] == intent and intent in owner_stdio._ACTIONS
    plan = Plan(tmp_path, monkeypatch)
    shown = plan.plan(intent).card
    assert tuple(card["keys"]) == team_projects.CARD_KEYS == tuple(sorted(shown))
    assert set(shown["origin"]) == set(card["originKeys"])
    assert re.fullmatch(card["addedOrigin"], shown["origin"]["local"])
    assert ("notes" in shown["projects"]) is card["projectsHoldName"][intent]
    assert shown["bots"] and all(sorted(bot) == card["botKeys"] and bot["step"] in card["botSteps"] for bot in shown["bots"])
    assert re.fullmatch(card["request_id"], shown["request_id"])
    assert shown["expires_at"] - 1000.0 == card["planSeconds"] == owner_setup.PLAN_SECONDS


def test_the_card_bounds_and_decision():
    card = FIXTURE["card"]
    assert card["projectsMax"] == projects_edit.TEAM_LIMIT and card["botsMax"] == team_projects.RESTART_LIMIT
    assert re.fullmatch(card["request_id"], str(uuid4()))
    assert card["named"] is False
    assert set(card["decisionKeys"]) == set(owner_stdio._FIELDS["decide"]) | {"type"}


def test_the_result_keys(tmp_path, monkeypatch, home):  # noqa: F811
    result = FIXTURE["result"]
    change, _ = _applied(monkeypatch, Plan(tmp_path, monkeypatch), "add_project")
    answer = change.apply()
    assert sorted(answer) == result["keys"] and answer["state"] == result["state"]


def test_every_refusal_code_is_one_core_can_send():
    refusals = FIXTURE["refusals"]
    for code in {*refusals["beforeCard"], *refusals["admission"], *refusals["afterYes"], *refusals["teamFile"],
                 *refusals["notPrefixed"]}:
        assert f'"{code}"' in SOURCES, code
    assert set(refusals["teamFile"]) <= set(refusals["beforeCard"])
    assert set(refusals["data"]) == {"project_in_use"} and refusals["data"]["project_in_use"] == ["task_title"]
    assert '"task_title"' in SOURCES
    assert refusals["readyPrefix"] == "ready_" and 'prefix="ready_"' in SOURCES
    assert set(refusals["readyAfter"]) == {"add_project", "new_project"}
    for code in refusals["afterYes"]:
        ending = host_owner_setup._installed_ending(owner_stdio.StdioRefused(code), prefix=refusals["readyPrefix"])
        assert ending == refusals["readyPrefix"] + code


def test_the_read_keys(tmp_path, home, monkeypatch):  # noqa: F811
    read = FIXTURE["read"]
    from claudlobby.commands.owner_api_stdio import _FIELDS
    assert read["operation"] == "setup-projects" and read["input"] == [] and _FIELDS["setup-projects"] == ()
    assert read["projectsMax"] == projects_read.TEAM_LIMIT and read["localMax"] == projects_read.LOCAL_LIMIT
    (tmp_path / "data").mkdir()
    computer = Computer(tmp_path / "data", tmp_path, monkeypatch, home)
    shop = shared(home, "shop")
    computer.team("web-app", [local_entry(shop, "shop"), {"name": "site", "origin": {"github": "example-org/site"}}])
    computer.team("edited", [local_entry(shop, "shop")], edit="# changed\n")
    request = str(uuid4())
    computer.record = {"request_id": request, "phase": "quiesce",
                       "mission_edit": {"kind": "projects", "fleet": "web-app", "change": {}}}
    answer = computer.read()
    assert sorted(answer) == read["answer"]
    teams = {team["fleet"]: team for team in answer["teams"]}
    assert all(sorted(team) == read["team"] for team in teams.values())
    assert {team["editable"] for team in teams.values()} <= set(read["editable"])
    assert teams["edited"]["editable"] == "team_file_edited" and teams["web-app"]["editable"] is None
    assert sorted(teams["web-app"]["change"]) == read["change"] and teams["web-app"]["change"]["state"] in read["changeStates"]
    rows = teams["web-app"]["projects"]
    assert all(sorted(row) == read["project"] and row["why"] in read["why"] for row in rows)
    assert {"github_project"} | {None} == {row["why"] for row in rows}
    assert all(state in read["copyStates"] for row in rows for state in row["copies"].values())
    assert answer["local"] and all(sorted(row) == read["local"] for row in answer["local"])
    state = read["state"]
    assert state["path"] == ["team", "projects_change"] and state["keys"] == ["request_id", "state"]
    assert set(state["states"]) == set(read["changeStates"]) - {"none"}
    assert teams["web-app"]["more"] is teams["edited"]["more"] is False
    assert projects_read.change_record(computer.package.installation, computer.root)[1:3] == ("changing", request)
    monkeypatch.setattr(git_update, "read_update", lambda installation: (_ for _ in ()).throw(git_update.UpdateError("damaged")))
    change = owner_setup.SetupEngine._projects_change(SimpleNamespace(root=computer.root), computer.package)
    assert sorted(change) == state["keys"] and change["state"] == "unknown" and change["state"] in state["states"]
    assert {team["change"]["state"] for team in computer.read()["teams"]} == {"unknown"}
