"""Engineer mission authoring and review across the core command boundary."""
import json
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import mission_edit as edit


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
