"""Team and member mission authoring and review across the core command boundary."""
import json
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import mission_edit as edit
from claudlobby.plane.mission_request import valid_request


@pytest.mark.parametrize("target,accepted", [
    *((target, True) for target in ("team", "bot:sample-lead", "bot:team", "bot:QA_2")),
    *((target, False) for target in ("", "other", "bot:", "bot:bad/name", "bot:two words", "bot:lead\n", None, 1, {})),
])
def test_a_mission_request_names_the_team_or_one_plain_bot_name(target, accepted):
    assert valid_request("mission-read", {"room": "sample", "target": target}) is accepted


@pytest.mark.parametrize("engineer", [
    'mission: "Old goal" # retained\n      model: sample',
    'mission: |\n        Old goal\n      model: sample',
    'model: sample',
])
def test_single_field_preserves_neighbor_and_comments(engineer):
    source = ("# team declaration\nfleet:\n  bots:\n    engineer:\n      " + engineer + "\n").encode()
    result = edit.replace_mission(source, 'Check "quoted" samples: carefully')
    assert result.startswith(b"# team declaration\n")
    assert yaml.safe_load(result)["fleet"]["bots"]["engineer"] == {
        "mission": 'Check "quoted" samples: carefully', "model": "sample"}
    if b"# retained" in source:
        assert b"# retained" in result


def test_inline_mapping_and_inherited_field():
    source = b"fleet: {bots: {engineer: {model: sample}, helper: {}}}\n"
    assert edit.replace_mission(source, "Build examples") == source.replace(
        b"{model:", b'{mission: "Build examples", model:')


def test_refuse_a_shared_scalar_without_mutating_its_alias():
    source = b"fleet: {bots: {engineer: {mission: &goal Build}, helper: {mission: *goal}}}\n"
    with pytest.raises(edit.MissionError):
        edit.replace_mission(source, "Review")


@pytest.mark.parametrize("target", ["team", "bot:team", "bot:sample-lead"])
def test_target_only_changes_its_own_mission(target):
    source = (b"fleet:\r\n  mission: Old # team\r\n  mission_file: charter.md\r\n"
              b"  bots:\r\n    team: {mission: Old} # member\r\n    sample-lead: {}\r\n")
    expected = yaml.safe_load(source)
    team = expected["fleet"]
    selected = team if target == "team" else team["bots"][target[4:]]
    selected["mission"] = "New"
    result = edit.replace_mission(source, "New", target)
    assert yaml.safe_load(result) == expected
    assert result.count(b"\r\n") == source.count(b"\r\n")
    assert b"# team" in result and b"# member" in result


@pytest.mark.parametrize("target", ["bot:missing", "bot:", "team.mission", "sample", "bot:../sample"])
def test_target_cannot_add_a_member_or_select_another_field(target):
    with pytest.raises(edit.MissionError):
        edit.replace_mission(b"fleet: {bots: {sample: {}}}\n", "New", target)


@pytest.mark.parametrize("target", ["team", "bot:sample"])
def test_fill_blank_mission_without_losing_comments(target):
    source = b"fleet:\n  mission: # shared\n  bots:\n    sample:\n      mission: # personal\n"
    comment = b"# shared" if target == "team" else b"# personal"
    assert edit.replace_mission(source, "New", target) == source.replace(comment, b'"New" ' + comment)


def test_insert_into_anchored_flow_mappings():
    source = b"fleet: &group {bots: {sample: &member {}}}\n"
    assert edit.replace_mission(source, "New", "team") == source.replace(b"{bots", b'{mission: "New", bots')
    assert edit.replace_mission(source, "New", "bot:sample") == source.replace(b"{}", b'{mission: "New"}')


def test_exposes_original_request_after_rollover(tmp_path):
    from uuid import uuid4
    request = str(uuid4())
    package = SimpleNamespace(installation=SimpleNamespace(data_root=tmp_path))
    history = tmp_path / "state/mission-operations"
    history.mkdir(parents=True)
    (history / (request + ".json")).write_text(json.dumps(
        {"fleet": "sample", "request_id": request, "review": "digest", "phase": "done"}))
    assert edit.mission_status(package, "sample", request)["phase"] == "done"
    with pytest.raises(edit.MissionError):
        edit.mission_status(package, "another", request)


@pytest.mark.parametrize("state", ["pending", "entered", "finished"])
@pytest.mark.parametrize("error", [OSError("acknowledgement unavailable"), subprocess.TimeoutExpired("start", 30)])
def test_lost_native_acknowledgement_uses_only_the_original_worker_entry(monkeypatch, state, error):
    from uuid import uuid4

    request = str(uuid4())
    installation = object()
    package = SimpleNamespace(installation=installation)

    def lost_ack(actual_installation, dispatch, actual_request):
        assert actual_installation is installation and actual_request == request
        raise error

    def receipt(actual_installation, fleet, actual_request):
        assert actual_installation is installation and fleet == "sample" and actual_request == request
        return {"request_id": request, "phase": "quiesce", "dispatch": state}

    monkeypatch.setattr(edit, "_run_dispatched", lost_ack)
    monkeypatch.setattr(edit, "_receipt", receipt)
    if state == "pending":
        with pytest.raises(edit.UpdateError, match="Native dispatch could not be confirmed"):
            edit._dispatch_and_read(package, "sample", request, object())
    else:
        assert edit._dispatch_and_read(package, "sample", request, object()) == {
            "request_id": request, "phase": "quiesce", "dispatch": state}
