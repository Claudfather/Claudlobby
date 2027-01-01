"""The answer run's exact key sets, against the one fixture every side shares (tests/fixtures/answer-keys.json).

The website keeps a copy of the same JSON and tests it against its own code; the two copies are kept equal by
hand, so a key changed on one side only fails on that side.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from claudlobby.commands import owner_stdio
from claudlobby.plane import team_answer
from claudlobby.operation_context import sender_name_form
from tests.test_team_answer import ALIAS, Team, _merge_request, _receipt, estate, tmp_path, cold, installed, active  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests/fixtures/answer-keys.json").read_text())


@pytest.fixture
def team(estate, tmp_path, monkeypatch):  # noqa: F811
    return Team(estate, tmp_path, monkeypatch)


def test_the_start_intent_keys():
    start = FIXTURE["start"]
    permission_id = "perm_" + "0123456789abcdef" * 2
    assert re.fullmatch(start["permission_id"], permission_id)
    for decision in start["decisions"]:
        assert owner_stdio._answer_intent({"permission_id": permission_id, "decision": decision})
    keys = start["frame"]["keys"]
    assert keys == sorted(keys) and not owner_stdio._answer_intent({"permission_id": permission_id})
    assert not owner_stdio._answer_intent({"permission_id": permission_id, "decision": "approve", "x": 1})
    assert not owner_stdio._answer_intent({"permission_id": permission_id, "decision": "revoke"})
    script = (ROOT / "claudlobby/preinstall/owner-guide-v1.sh").read_text()
    prelude = start["prelude"]
    assert f'"{prelude["key"]}" in value' in script
    assert all(f'"{other}" in value' in script for other in prelude["exclusiveWith"])


def test_the_card_keys_for_merge_and_other_kinds(team):
    card = FIXTURE["card"]
    common = set(card["common"])
    task, commit, merge = _merge_request(team, "APPROVE {commit}")
    merged = team.plan(merge).card
    assert set(merged) == common | set(card["merge"]) and set(merged["task"]) == set(card["task"])
    assert set(merged["review"]) == set(card["review"]) and merged["review"]["state"] in card["reviewStates"]
    assert merged["review"]["verdict"] in card["reviewVerdicts"] and merged["kind"] == card["kinds"]["merge"]
    assert len(merged["review"]["text"]) <= card["reviewTextMax"]
    assert team_answer.REVIEW_TEXT == card["reviewTextMax"]
    for kind in card["kinds"]["other"]:
        other = team.plan(team.ask(team.task(), kind, "the target")).card
        assert set(other) == common | set(card["other"]) and other["kind"] == kind
    assert "answer_request" == card["action"] and card["action"] in owner_stdio._ACTIONS
    assert team.plan(merge, "decline").card is None and card["decisionWithoutCard"] == "decline"


def test_the_alias_echo(team):
    echo = FIXTURE["alias_echo"]
    assert set(echo["cards"]) <= owner_stdio._ACTIONS
    assert set(echo["decisionKeys"]) == owner_stdio._FIELDS["decide"] | {"actor_alias", "type"}
    assert echo["declineAlias"] is None  # the card is closed, and nothing is recorded
    # A no that names the person as a yes does is recorded there and then, on this one card.
    assert echo["namedNo"] == [FIXTURE["card"]["action"]]
    task, commit, merge = _merge_request(team, "APPROVE {commit}")
    assert team.plan(merge).no().decision == FIXTURE["card"]["decisionWithoutCard"]
    # The shared form and length against core's own rule (sender_alias_refusal's form check): they agree.
    form, (low, high) = re.compile(echo["form"]), echo["nameLength"]
    import itertools
    names = ["".join(chars) for size in range(1, 5) for chars in itertools.product("a1-A_", repeat=size)]
    names += ["a" * 40, "a" * 41, "a" * 39 + "-", "a" * 38 + "-b", "ab" * 20, "a-" * 20 + "b", "é1"]
    for name in names:
        shared = form.fullmatch("human:" + name) is not None and low <= len(name) <= high
        core = sender_name_form("human:" + name)
        assert shared == core, name


def test_the_result_and_request_list_keys(team):
    task, commit, merge = _merge_request(team, "APPROVE {commit}")
    result = {"state": FIXTURE["result"]["state"], **team_answer.answer(team.access, team.package, team.plan(merge))}
    assert sorted(result) == FIXTURE["result"]["keys"]
    ask = team.ask(team.task("Ship it"), "deploy", "the shop")
    listed = team_answer.waiting(team.access, team.package)
    assert sorted(listed) == FIXTURE["requests"]["answer"] and listed["requests"][0]["permission_id"] == ask.permission_id
    assert sorted(listed["requests"][0]) == FIXTURE["requests"]["row"]
    assert team_answer.LIST_LIMIT == FIXTURE["requests"]["rowsMax"]
    state = FIXTURE["requests"]["state"]
    assert team_answer.COUNT_CAP == state["max"]
    assert listed["unread"] == [] and team_answer.waiting_count(team.access, team.package) == 1
    _receipt(team, ask).write_text("{")  # one request that cannot be read
    assert team_answer.waiting(team.access, team.package)["unread"] == ["example"]
    assert team_answer.waiting_count(team.access, team.package) is state["cannotTell"] is None
    assert FIXTURE["requests"]["operation"] == "setup-requests" and FIXTURE["requests"]["input"] == []
    from claudlobby.commands.owner_api_stdio import _FIELDS
    assert _FIELDS["setup-requests"] == ()


def test_every_refusal_code_is_one_core_can_send():
    sources = "".join((ROOT / path).read_text() for path in (
        "claudlobby/plane/team_answer.py", "claudlobby/plane/owner_connected.py",
        "claudlobby/commands/host_owner_setup.py"))
    for code in FIXTURE["refusals"]:
        assert f'"{code}"' in sources, code
