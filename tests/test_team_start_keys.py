"""The first team's start shapes, against the one fixture every side shares (tests/fixtures/team-start-keys.json).

The website keeps a byte-for-byte copy of the same JSON and tests it against its own code, so a shape changed
on one side only fails on that side. Also: the real size of the biggest card against the frame limit.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from claudlobby.commands import owner_stdio
from claudlobby.config import PROJECT_NAME_RE
from claudlobby.plane import team_start
from claudlobby.stdio_json import wire
from tests.test_team_start import Started

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests/fixtures/team-start-keys.json").read_text())


def test_the_start_intent_shapes():
    intent = FIXTURE["intent"]
    assert intent["key"] == "start_team" and intent["key"] in owner_stdio._ACTIONS
    for shape in intent["shapes"]:
        assert owner_stdio._team_intent({key: True if key == "again" else "Build it" for key in shape})
    for again in (False, 1, None, "true"):
        assert not owner_stdio._team_intent({"goal": "x", "again": again})
    assert not owner_stdio._team_intent({"goal": "x", "project": FIXTURE["project"]["default"]})
    assert owner_stdio._team_intent({"goal": "x" * intent["goalMax"]})
    assert not owner_stdio._team_intent({"goal": "x" * (intent["goalMax"] + 1)})


def test_the_project_name_and_card_patterns():
    project = FIXTURE["project"]
    assert project["name"] == "^" + PROJECT_NAME_RE.pattern + "$"
    for name in ("a", "a" * 40, project["default"], project["next"]):
        assert re.fullmatch(project["name"], name)
        assert re.fullmatch(project["card"], team_start._shown_path(name)) and len(team_start._shown_path(name)) <= project["cardMax"]
    for name in ("A", "1a", "a" * 41, "a.b", "a/b", ""):
        assert not re.fullmatch(project["name"], name) and not re.fullmatch(project["card"], team_start._shown_path(name))
    assert re.fullmatch(project["card"], "~/claudfather-projects/first-project.git")[1] == project["default"]
    assert not re.fullmatch(project["card"], "~/claudfather-projects/first-team")


def test_the_card_keys_and_the_refusals(tmp_path, monkeypatch):
    computer = Started(tmp_path, monkeypatch)
    plan = computer.plan()
    card = FIXTURE["card"]
    # The card the run asks is the plan's whole card with its plan id and expiry.
    assert sorted({**plan["card"], "plan_id": plan["plan_id"], "expires_at": plan["expires_at"]}) == card["keys"]
    assert sorted(plan["card"]["team"]) == card["team"]
    project = FIXTURE["project"]
    assert re.fullmatch(project["card"], plan["card"]["project"])[1] == plan["project"] == project["default"]
    # A start with no goal: the same keys, its goal null (the website draws both cards with goal null).
    assert card["goalNullFor"] == ["finish_team", "start_team"]
    bare = computer.plan(None)
    assert sorted({**bare["card"], "plan_id": bare["plan_id"], "expires_at": bare["expires_at"]}) == card["keys"]
    assert bare["card"]["goal"] is None
    computer.take()
    assert computer.plan()["project"] == project["next"]
    # Every refusal in the fixture is one core can send, but `other`, the website's own. The website words each one.
    sources = "".join((ROOT / path).read_text() for path in (
        "claudlobby/plane/team_start.py", "claudlobby/commands/host_owner_setup.py", "claudlobby/commands/owner_stdio.py",
        "claudlobby/preinstall/owner-guide-v1.sh"))
    for code in set(FIXTURE["refusals"]) - {"other"}:
        assert f'"{code}"' in sources, code


def test_the_worst_case_card_fits_a_frame_with_room_to_spare(tmp_path, monkeypatch, capsys):
    """The longest goal (2000 code points of four bytes each) on the longest name the plan picks, in the proposal
    frame as the run sends it (the last frame the run may send)."""
    computer = Started(tmp_path, monkeypatch)
    for number in range(1, team_start.MAX_NAMES):
        computer.take("first-project" if number == 1 else f"first-project-{number}")
    plan = computer.plan("\U0001F600" * 2000)
    assert plan["project"] == f"first-project-{team_start.MAX_NAMES}" and len(plan["card"]["goal"]) == 2000
    scope = {**plan["card"], "plan_id": plan["plan_id"], "expires_at": plan["expires_at"]}
    proposal = {"action": "start_team", "scope": scope, "expires_at": plan["expires_at"]}
    frame = wire({"proposal_id": "f" * 32, "digest": hashlib.sha256(wire(proposal).rstrip(b"\n")).hexdigest(),
                  "proposal": proposal, "version": 1, "type": "proposal", "seq": owner_stdio.MAX_FRAMES,
                  "session_id": "f" * 32})
    margin = FIXTURE["card"]["outputBytes"] - len(frame)
    with capsys.disabled():
        print(f"\nworst-case start_team card frame: {len(frame)} bytes, margin {margin} to {FIXTURE['card']['outputBytes']}")
    assert FIXTURE["card"]["outputBytes"] == owner_stdio.OUTPUT_BYTES and margin > 4096
