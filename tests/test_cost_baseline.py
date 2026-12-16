"""Validate the counter and path inventory without a speed threshold."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest

from harness.cost_baseline import HOOK_SAMPLES, execves, hook_sets, prime_recipient
from tests.conftest import constructed_env


HOOK_PATHS = ["PreToolUse.Bash", "PreToolUse.Read", "PostToolUse.Bash", "PostToolUse.Read",
              "UserPromptSubmit", "Stop"]


def test_recorded_inputs_keep_provider_pairs_and_rebase_paths(tmp_path):
    tmp_path = tmp_path / 'bot "with quotes"'
    group = [{"hooks": [{"type": "command", "command": "example"}]}]
    settings = {"hooks": dict.fromkeys(("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop"), group)}
    rows = list(hook_sets(settings, tmp_path, HOOK_SAMPLES.read_bytes()))
    assert [label for label, _ in rows] == HOOK_PATHS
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


def control_cli(monkeypatch, *receipts, elapsed=2.0, send=None):
    from harness import cost_baseline

    calls = []
    now = 0.0
    if send is None:
        send = {"ok": False, "error": {"code": "delivery_unknown"},
                "data": {"delivery": "submitted", "receipt_observation": "no_history", "message_id": "control"}}
    replies = iter([send, *receipts])

    def advance(seconds):
        nonlocal now
        now += seconds

    def run(command, *, timeout, **kwargs):
        calls.append(command)
        reply = next(replies)
        if command[2] == "receipt":
            assert timeout == float(command[-1])
            advance(elapsed)
        if isinstance(reply, subprocess.TimeoutExpired):
            raise reply
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reply))

    monkeypatch.setattr(cost_baseline, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(cost_baseline.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("code,data", [
    ("delivery_unknown", {"delivery": "submitted", "receipt_observation": "unavailable",
                          "integrity_verdict": "unknown", "recording": "committed"}),
    ("delivery_failed", {"delivery": "failed", "transport_reason": "native session precheck dropped the send"}),
    ("unavailable", None),
])
def test_control_reports_send_outcome_without_repeating_it(tmp_path, monkeypatch, code, data):
    send = {"ok": False, "error": {"code": code, "message": "private detail"}, "data": data}
    calls = control_cli(monkeypatch, send=send)
    with pytest.raises(RuntimeError) as exc:
        prime_recipient(["cli"], {}, tmp_path)
    assert [args[2] for args in calls] == ["send"]
    message = str(exc.value)
    assert f"code={code}" in message and "private detail" not in message
    for key, value in (data or {}).items():
        assert f"{key}={value!r}" in message


def test_control_waits_for_one_receipt_without_repeating_the_send(tmp_path, monkeypatch):
    calls = control_cli(monkeypatch, {"ok": False, "error": {"code": "receipt_unobservable"}},
                        {"ok": True, "data": {"integrity_verdict": "delivered"}})
    prime_recipient(["cli"], {}, tmp_path)
    assert calls[0][:3] == ["cli", "message", "send"]
    assert calls[1:] == [["cli", "message", "receipt", "control", "--wait", str(wait)] for wait in (15.0, 12.75)]


@pytest.mark.parametrize("code", ["receipt_mismatch", "unavailable"])
def test_control_stops_on_an_unverified_receipt(tmp_path, monkeypatch, code):
    calls = control_cli(monkeypatch, {"ok": False, "error": {"code": code}})
    with pytest.raises(RuntimeError, match=rf"lacks a verified receipt \({code}\)"):
        prime_recipient(["cli"], {}, tmp_path)
    assert [args[2] for args in calls] == ["send", "receipt"]


@pytest.mark.parametrize("reply", [
    subprocess.TimeoutExpired(["cli"], 15),
    {"ok": True, "data": {"integrity_verdict": "delivered"}},
])
def test_control_rejects_a_late_receipt(tmp_path, monkeypatch, reply):
    calls = control_cli(monkeypatch, reply, elapsed=16.0)
    with pytest.raises(RuntimeError, match="timeout"):
        prime_recipient(["cli"], {}, tmp_path)
    assert [args[2] for args in calls] == ["send", "receipt"]


@pytest.mark.harness
def test_cost_baseline_on_disposable_canary(test_cli):
    script = Path(__file__).resolve().parents[1] / "harness/cost_baseline.py"
    result = subprocess.run([sys.executable, script], text=True, capture_output=True,
                            env=constructed_env())
    assert result.returncode == 0, (result.stdout, result.stderr)
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    expected = set(HOOK_PATHS) | {"keepalive", "fleet.pulse", "fleet.reconcile", "message.send", "noop"}
    assert len(rows) == len(expected)
    assert {row["path"] for row in rows} == expected
    digest = hashlib.sha256(HOOK_SAMPLES.read_bytes()).hexdigest()
    for row in rows:
        if row["path"] in HOOK_PATHS:
            assert row["hook_samples_sha256"] == digest
        assert not row["failed_exits"]
        assert row["commands"] > 0 and len(row["load"]) == 3 and row["started_utc"]
        assert isinstance(row["wall_ms"], (float, int))
        if sys.platform == "linux":
            assert row["counter"] == "strace" and row["execve"] >= row["commands"]
        else:
            assert row["counter"] == "wall only" and row["execve"] is None
