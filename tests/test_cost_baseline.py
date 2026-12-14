"""Validate the counter and path inventory without a speed threshold."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from harness.cost_baseline import execves, hook_sets
from tests.conftest import constructed_env


def test_replay_matches_the_whole_tool_in_settings_order(tmp_path):
    groups = [{"matcher": pattern, "hooks": [{"type": "command", "command": command}]}
              for pattern, command in (("", "always"), ("Re", "prefix"), ("Bash|Read", "both"),
                                       ("Bash", "shell"), ("*", "all"))]
    settings = {"hooks": dict(PreToolUse=groups, PostToolUse=[], UserPromptSubmit=[], Stop=[])}
    replay = dict(hook_sets(settings, tmp_path))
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
    expected = {"PreToolUse.Bash", "PreToolUse.Read", "PostToolUse.Bash", "PostToolUse.Read",
                "UserPromptSubmit", "Stop", "keepalive", "fleet.pulse", "fleet.reconcile",
                "message.send", "noop"}
    assert len(rows) == len(expected)
    assert {row["path"] for row in rows} == expected
    for row in rows:
        assert not row["failed_exits"]
        assert row["commands"] > 0 and len(row["load"]) == 3 and row["started_utc"]
        assert isinstance(row["wall_ms"], (float, int))
        if sys.platform == "linux":
            assert row["counter"] == "strace" and row["execve"] >= row["commands"]
        else:
            assert row["counter"] == "wall only" and row["execve"] is None
