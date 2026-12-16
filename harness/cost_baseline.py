"""One sample of each #3070 path on a fresh offline canary. No root argument.

The separate --inventory SPEC scenario reads pre-provisioned disposable
installations only. See documentation/discovery-benchmark.md.

Run with the prepared export's .venv/bin/python. stdout is JSON Lines. Hook
sets replay the recorded, de-identified inputs in cost_hook_samples.json in
settings order. Measurement excludes setup and teardown. For each set, sum
the command wall times to measure sequential service cost. Linux counts execve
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
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import uuid

from claudlobby.canary import Canary
from claudlobby.canary_agent import HOOK_SHELL, hook_commands
from claudlobby.context import native_environment
from claudlobby.paths import Paths
from claudlobby.resources import get_resources, selected_cli

HOOK_SAMPLES = Path(__file__).with_name("cost_hook_samples.json")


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


def hook_sets(settings, directory, recordings):
    def bind_paths(record):
        # Bind after JSON decoding so quotes in paths remain data.
        for key, value in record.items():
            if isinstance(value, str) and (value == "$BOT_DIR" or value.startswith("$BOT_DIR/")):
                record[key] = str(directory) + value.removeprefix("$BOT_DIR")
        return record

    for data in json.loads(recordings, object_hook=bind_paths):
        event = data["hook_event_name"]
        tool = data.get("tool_name", "")
        payload = json.dumps(data)
        commands = [([*HOOK_SHELL, cmd], payload) for cmd in hook_commands(settings, event, tool)]
        yield event + ("." + tool if tool else ""), commands


def prime_recipient(cli, env, root):
    """Wait for the first real receiver proof without retrying the send."""
    def call(*args, timeout=60):
        run = subprocess.run([*cli, "message", *args], env=env, cwd=root,
                             text=True, capture_output=True, timeout=timeout)
        return json.loads(run.stdout)

    response = call("send", "--to", "manager", "--text", "Canary receipt control",
                    "--request-id", str(uuid.uuid4()))
    if response["ok"] and response["data"]["delivery"] == "received":
        return
    data = response["data"] or {}
    code = (response["error"] or {}).get("code")
    if (code != "delivery_unknown" or data.get("delivery") != "submitted"
            or data.get("receipt_observation") != "no_history"):
        # A send can be submitted but lack proof. Report the public outcome
        # without dumping the request, the installation or the CLI output.
        fields = ("recording", "delivery", "transport_reason", "receipt_observation", "integrity_verdict")
        details = [f"code={code}"]
        details.extend(f"{key}={data[key]!r}" for key in fields if data.get(key) is not None)
        raise RuntimeError(f"canary control send unverified ({', '.join(details)})")
    deadline = time.monotonic() + 15
    # No history returns immediately. Once the hook stages its proof,
    # let the public read wait for ingest within the same observation window.
    reason = "timeout"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            observed = call("receipt", data["message_id"], "--wait", str(remaining), timeout=remaining)
        except subprocess.TimeoutExpired:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            break
        if observed["ok"] and observed["data"]["integrity_verdict"] == "delivered":
            return
        code = (observed["error"] or {}).get("code", "unverified")
        if code != "receipt_unobservable":
            reason = code
            break
        time.sleep(min(0.25, left))
    raise RuntimeError(f"canary control lacks a verified receipt ({reason})")


def samples(fixture):
    canary = Canary(fixture["id"])
    if canary.check() is None or any(fixture[key] != value for key, value in canary.describe().items()):
        raise RuntimeError("unverified canary output")
    root = canary.install.data_root
    fleet = fixture["fleet"]
    paths = Paths(root, package=get_resources(installation=canary.install), fleet_dir=root / "local" / fleet)
    directory = paths.bot_runtime("manager")
    env = {**canary.environment(), "PLANE_EMIT_DISABLED": "1"}
    context = {**env, **native_environment(paths), "BOT_DIR": str(directory),
               "BOT_ID": "manager", "BOT_NAME": "manager", "FLEET_NAME": fleet}
    settings = json.loads((directory / ".claude/settings.local.json").read_text())
    recordings = HOOK_SAMPLES.read_bytes()
    digest = hashlib.sha256(recordings).hexdigest()
    replay = list(hook_sets(settings, directory, recordings))
    # Sample the idle manager before tool events advance its activity clock.
    yield measure([([paths.package.runtime_native / "keepalive.sh", directory], None)],
                  label="keepalive", env=context, directory=directory)
    for label, commands in replay:
        yield {**measure(commands, label=label, env=context, directory=directory),
               "hook_samples_sha256": digest}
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
    if sys.argv[1:2] == ["--inventory"] and len(sys.argv) == 3:
        from cost_inventory import benchmark
        return benchmark(Path(sys.argv[2]))
    if len(sys.argv) != 1:
        raise SystemExit("usage: python harness/cost_baseline.py [--inventory SPEC]")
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
