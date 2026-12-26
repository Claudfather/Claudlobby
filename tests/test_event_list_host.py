"""#2109: `event list --host` shows the operator what is recorded for the computer, and refuses a bot."""

import json
import subprocess
import sys

import pytest

from claudlobby.__main__ import main
from claudlobby.commands import operator_context
from claudlobby.plane.emit_api import emit_batch
from tests.plane_fixtures import F, _env, _scene
from tests.test_plane_events_door import _drop_plane, _land

AT = "2026-06-10T10:00:00+00:00"


@pytest.fixture
def scene(tmp_path):
    root, *_ = _scene(tmp_path)
    _land(root, "alpha", "session_missing", AT, {"session": "alpha"})
    _land(root, "fleet", "reload_failed", AT, {"reason": "of the team"})
    return root


def _host_row(root, event="disk_high", data=None):
    [landed] = emit_batch(root, [{
        "event_type": "system", "emitter": "disk-monitor", "fleet": "_host", "occurred_at": AT,
        "source_ref": "fleet-events:sha:" + "ab" * 16,
        "payload": {"event": event, "subject_kind": "host", "subject": "a-computer",
                    "data": {"source": "disk-monitor", "legacy_ts": AT, "data": data or {"mount": "/backup"}}}}])
    assert landed.status == "committed", landed
    return landed.event_id


def _list(root, *args, before=(), **env):
    return subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(root), *before, "event", "list", "--host",
                           *args], capture_output=True, text=True, timeout=180, env=_env(root, **env))


@pytest.fixture
def operators_list(scene, monkeypatch, capsys):
    """The command as an operator's shell runs it: only an installed computer can tell that it is one."""
    asked = []
    monkeypatch.setattr(operator_context, "require_operator_context", asked.append)

    def run(*args):
        asked.clear()
        code = main(["--root", str(scene), "event", "list", "--host", *args])
        told = capsys.readouterr()
        assert (code, asked) == (0, [scene]), told
        return told.out
    return run


def test_the_operator_reads_the_computers_events_with_their_text(scene, operators_list):
    event_id = _host_row(scene)
    data = json.loads(operators_list("--json"))["data"]
    assert [(one["event_id"], one["bot"], one["type"], one["source"], one["data"]) for one in data["items"]] == [
        (event_id, "host", "disk_high", "disk-monitor", {"mount": "/backup"})]
    first = operators_list().splitlines()[0]
    assert first.split("\t") == [
        event_id, "2026-06-10T10:00:00Z", "host", "disk_high", "disk-monitor", '{"mount": "/backup"}']


def test_an_event_whose_details_were_cut_says_so(scene, operators_list):
    _host_row(scene, data={"message": "x" * 20_000})
    [item] = json.loads(operators_list("--json"))["data"]["items"]
    assert item["detail_truncated"] and item["data"] == {}
    assert operators_list().splitlines()[0].split("\t")[-1] == "(truncated)"


def test_a_bot_is_refused_before_anything_is_read(scene):
    _host_row(scene)
    for plane in ("there", "gone"):
        told = _list(scene, "--json", BOT_ID="alpha")
        error = json.loads(told.stdout)["error"]
        assert told.returncode and error["code"] == "conflict" and "operator shell" in error["message"], plane
        assert "/backup" not in told.stdout + told.stderr
        _drop_plane(scene)


@pytest.mark.parametrize(("before", "args"), [((), ("--bot", "alpha")), (("--fleet", F), ())])
def test_the_computers_events_belong_to_no_team_and_no_bot(scene, before, args):
    told = _list(scene, "--json", *args, before=before)
    error = json.loads(told.stdout)["error"]
    assert error["code"] == "invalid_argument" and "belongs to no fleet and no bot" in error["message"]


def test_a_computer_without_events_says_what_was_looked_at(operators_list):
    assert operators_list("--since", "2026-06-01T00:00:00Z").splitlines()[:2] == [
        "No events found.", "Looked at: this computer; --since 2026-06-01T00:00:00Z."]
