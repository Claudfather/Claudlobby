"""Validate the counter and path inventory without a speed threshold."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from uuid import UUID

import pytest

from harness.cost_baseline import HOOK_SAMPLES, execves, hook_sets
from tests.conftest import constructed_env


def test_recorded_inputs_keep_provider_pairs_and_rebase_paths(tmp_path):
    tmp_path = tmp_path / 'bot "with quotes"'
    group = [{"hooks": [{"type": "command", "command": "example"}]}]
    settings = {"hooks": dict.fromkeys(("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop"), group)}
    rows = list(hook_sets(settings, tmp_path, HOOK_SAMPLES.read_bytes()))
    assert [label for label, _ in rows] == [
        "PreToolUse.Bash", "PreToolUse.Read", "PostToolUse.Bash", "PostToolUse.Read", "UserPromptSubmit", "Stop"]
    inputs = {label: json.loads(commands[0][1]) for label, commands in rows}
    assert "$BOT_DIR" not in json.dumps(inputs)
    session, = {payload["session_id"] for payload in inputs.values()}
    assert str(UUID(session)) == session
    for payload in inputs.values():
        assert payload["cwd"] == str(tmp_path)
        assert Path(payload["transcript_path"]) == tmp_path / "data" / f"{session}.jsonl"
    assert inputs["PreToolUse.Read"]["tool_use_id"] != inputs["PreToolUse.Bash"]["tool_use_id"]
    for tool in ("Bash", "Read"):
        pre, post = inputs[f"PreToolUse.{tool}"], inputs[f"PostToolUse.{tool}"]
        assert pre["tool_input"] == post["tool_input"]
        assert pre["tool_use_id"] == post["tool_use_id"]
        assert "tool_response" not in pre
    assert inputs["PreToolUse.Bash"]["tool_input"]["command"] == "git status --short"
    assert inputs["PostToolUse.Bash"]["tool_response"]["stdout"] == ""
    read = inputs["PostToolUse.Read"]
    assert read["tool_input"]["file_path"] == str(tmp_path / "CLAUDE.md")
    assert read["tool_response"]["file"]["filePath"] == read["tool_input"]["file_path"]
    assert inputs["Stop"]["stop_hook_active"] is False


def test_replay_matches_the_whole_tool_in_settings_order(tmp_path):
    groups = [{"matcher": pattern, "hooks": [{"type": "command", "command": command}]}
              for pattern, command in (("", "always"), ("Re", "prefix"), ("Bash|Read", "both"),
                                       ("Bash", "shell"), ("*", "all"))]
    settings = {"hooks": dict(PreToolUse=groups, PostToolUse=[], UserPromptSubmit=[], Stop=[])}
    replay = dict(hook_sets(settings, tmp_path, HOOK_SAMPLES.read_bytes()))
    assert [cmd for cmd, _ in replay["PreToolUse.Read"]] == [
        ["/bin/bash", "-c", command] for command in ("always", "both", "all")]
    assert [cmd for cmd, _ in replay["PreToolUse.Bash"]] == [
        ["/bin/bash", "-c", command] for command in ("always", "both", "shell", "all")]


@pytest.mark.parametrize("errors", ["", "2"])
def test_count_execve_calls_with_or_without_errors(errors):
    summary = f"""
% time     seconds  usecs/call     calls    errors syscall
------ ----------- ----------- --------- --------- ----------------
100.00    0.001200          12       100         {errors} execve
------ ----------- ----------- --------- --------- ----------------
100.00    0.001200          12       100         {errors} total
"""
    assert execves(summary) == 100
    with pytest.raises(ValueError):
        execves(summary.replace("execve", "write"))


@pytest.mark.harness
def test_cost_baseline_on_disposable_canary(test_cli):
    script = Path(__file__).resolve().parents[1] / "harness/cost_baseline.py"
    result = subprocess.run([sys.executable, script], text=True, capture_output=True,
                            env=constructed_env())
    assert result.returncode == 0, (result.stdout, result.stderr)
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    hooks = {"PreToolUse.Bash", "PreToolUse.Read", "PostToolUse.Bash", "PostToolUse.Read",
             "UserPromptSubmit", "Stop"}
    expected = hooks | {"keepalive", "fleet.pulse", "fleet.reconcile", "message.send", "noop"}
    assert len(rows) == len(expected)
    assert {row["path"] for row in rows} == expected
    digest = hashlib.sha256(HOOK_SAMPLES.read_bytes()).hexdigest()
    for row in rows:
        if row["path"] in hooks:
            assert row["hook_samples_sha256"] == digest
        assert not row["failed_exits"]
        assert row["commands"] > 0 and len(row["load"]) == 3 and row["started_utc"]
        assert isinstance(row["wall_ms"], (float, int))
        if sys.platform == "linux":
            assert row["counter"] == "strace" and row["execve"] >= row["commands"]
        else:
            assert row["counter"] == "wall only" and row["execve"] is None
