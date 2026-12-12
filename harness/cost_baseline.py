"""One sample of each #3070 path on a fresh offline canary. No root argument.

Run with the prepared export's .venv/bin/python. stdout is JSON Lines. Hook
sets replay fixed synthetic provider inputs in settings order. The measurement
excludes preparation and teardown. For each set, sum the individual command
walls (sequential service cost, not provider scheduling). Linux counts execve
attempts, including failed lookups, in the measured process trees. strace
overhead is included. The independently supervised receiver is outside that
tree. Send is measured after one distinct, untimed handshake. A destination
with no history can return immediately while its first receipt is in flight.
On Darwin the counter is explicitly unavailable.

Turn off incidental emission for every measured invocation. The public message
command still requires its durable send and the receiving provider's actual
submit hook. A refused or unconfirmed operation is a failed sample.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import uuid

from claudlobby.canary import Canary
from claudlobby.context import native_environment
from claudlobby.paths import Paths
from claudlobby.resources import get_resources, selected_cli


def execves(summary):
    # % time, seconds, usecs/call, calls, [errors], syscall
    line, = [line.split() for line in summary.splitlines() if line.split()[-1:] == ["execve"]]
    return int(line[3])


def measure(commands, *, env, directory, label):
    linux = sys.platform == "linux"
    count = 0
    elapsed = 0
    failures = []
    trace = Path(env["TMPDIR"]) / "execve.summary"
    stamp = datetime.now(timezone.utc).isoformat()
    load = os.getloadavg()
    for argv, payload in commands:
        if linux:
            argv = ["strace", "-f", "-c", "-e", "trace=execve", "-o", trace, *argv]
        start = time.perf_counter_ns()
        run = subprocess.run(argv, cwd=directory, env=env, input=payload,
                             text=True, capture_output=True, timeout=180)
        elapsed += time.perf_counter_ns() - start
        if linux:
            count += execves(trace.read_text())
        if run.returncode:
            failures.append(run.returncode)
            detail = run.stderr[-400:]
            if label in {"message.send", "fleet.pulse", "fleet.reconcile"} and run.stdout:
                detail = json.loads(run.stdout)["error"]["code"]
            print(f"{label} exited {run.returncode}: {detail}", file=sys.stderr)
        elif label == "message.send" and json.loads(run.stdout)["data"]["delivery"] != "received":
            raise RuntimeError("incomplete message observation")
    if not commands:
        raise RuntimeError(f"no commands selected for {label}")
    return {"path": label, "started_utc": stamp, "system": platform.system(),
            "architecture": platform.machine(), "load": load, "commands": len(commands),
            "wall_ms": round(elapsed / 1_000_000, 3), "execve": count if linux else None,
            "counter": "strace" if linux else "wall only", "failed_exits": failures}


def hook_sets(settings, directory):
    inputs = {"Bash": {"command": "printf canary"}, "Read": {"file_path": str(directory / "CLAUDE.md")}}
    for event in ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop"):
        for tool in (inputs if event.endswith("ToolUse") else [""]):
            data = dict(hook_event_name=event, cwd=str(directory), session_id="canary-baseline")
            if tool:
                data.update(tool_name=tool, tool_input=inputs[tool])
            if event == "PostToolUse":
                data["tool_response"] = {"content": "canary"}
            if event == "UserPromptSubmit":
                data["prompt"] = "Canary measurement"
            if event == "Stop":
                data.update(stop_hook_active=False, last_assistant_message="Canary complete")
            commands = []
            for group in settings["hooks"][event]:
                if group.get("matcher") and not re.search(group["matcher"], tool):
                    continue
                for hook in group["hooks"]:
                    if hook["type"] != "command":
                        raise ValueError("unsupported provider hook type")
                    commands.append((["/bin/bash", "-c", hook["command"]], json.dumps(data)))
            yield event + ("." + tool if tool else ""), commands


def prime_recipient(cli, env, root):
    """Wait for the first real receiver proof without retrying the send."""
    def call(*args):
        run = subprocess.run([*cli, "message", *args], env=env, cwd=root,
                             text=True, capture_output=True, timeout=60)
        return json.loads(run.stdout)

    response = call("send", "--to", "manager", "--text", "Canary receipt control",
                    "--request-id", str(uuid.uuid4()))
    if response["ok"] and response["data"]["delivery"] == "received":
        return
    data = response["data"] or {}
    if (response["error"]["code"] != "delivery_unknown" or data.get("delivery") != "submitted"
            or data.get("receipt_observation") != "no_history"):
        raise RuntimeError("canary control was not submitted")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        observed = call("receipt", data["message_id"])
        if observed["ok"] and observed["data"]["integrity_verdict"] == "delivered":
            return
        if observed["error"]["code"] != "receipt_unobservable":
            break
        time.sleep(0.25)
    raise RuntimeError("canary control lacks a verified receipt")


def samples(fixture):
    canary = Canary(fixture["id"])
    if not canary.check() or any(fixture[key] != value for key, value in canary.describe().items()):
        raise RuntimeError("unverified canary output")
    root = canary.install.data_root
    fleet = fixture["fleet"]
    paths = Paths(root, package=get_resources(installation=canary.install), fleet_dir=root / "local" / fleet)
    directory = paths.bot_runtime("manager")
    env = {"HOME": fixture["home"], "TMPDIR": fixture["tmpdir"], "PATH": os.environ["PATH"],
           "LANG": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8", "PLANE_EMIT_DISABLED": "1"}
    if sys.platform == "linux":
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    context = {**env, **native_environment(paths), "BOT_DIR": str(directory),
               "BOT_ID": "manager", "BOT_NAME": "manager", "FLEET_NAME": fleet}
    settings = json.loads((directory / ".claude/settings.local.json").read_text())
    # Sample the idle manager before tool events advance its activity clock.
    yield measure([([paths.package.runtime_native / "keepalive.sh", directory], None)],
                  label="keepalive", env=context, directory=directory)
    for label, commands in hook_sets(settings, directory):
        yield measure(commands, label=label, env=context, directory=directory)
    cli = [canary.install.cli, "--root", root]
    for label, args in (
        ("fleet.pulse", ["fleet", "pulse"]),
        ("fleet.reconcile", ["fleet", "reconcile"]),
        ("message.send", ["message", "send", "--to", "manager", "--text", "Canary measurement",
                          "--request-id", str(uuid.uuid4())]),
    ):
        if label == "message.send":
            prime_recipient([*cli, "--fleet", fleet, "--json"], env, root)
        yield measure([([*cli, "--fleet", fleet, "--json", *args], None)],
                      label=label, env=env, directory=root)
    yield measure([([*cli, "_task-recheck-tick", fleet], None)], label="noop",
                  env={**env, "TASK_RECHECK_ENABLED": "0"}, directory=root)


def lifecycle(*args):
    run = subprocess.run([selected_cli(), "--json", "canary", *args], text=True, capture_output=True)
    if run.returncode:
        raise RuntimeError(f"canary {args[0]} failed: {run.stdout or run.stderr}")
    return json.loads(run.stdout)["data"]


def main():
    if len(sys.argv) != 1:
        raise SystemExit("usage: python harness/cost_baseline.py")
    fixture = lifecycle("up")
    failed = False
    try:
        for row in samples(fixture):
            print(json.dumps(row, sort_keys=True), flush=True)
            failed |= bool(row["failed_exits"])
    finally:
        lifecycle("down", fixture["id"])
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
