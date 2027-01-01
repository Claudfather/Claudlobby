"""One installed discovery cell for cost_baseline.py --inventory SPEC.

Use only independent disposable arms. This scenario has no provisioning,
send or teardown step. Private input format and qualification protocol in
documentation/discovery-benchmark.md. Only fixed labels and counts leave it.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import selectors
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from claudlobby.host_directory import load_hosts, validate_host_label
from claudlobby.standalone.installation import read_installation
from claudlobby.operator_protocol import OUTPUT_LIMIT
from claudlobby.stdio_json import unique_object

TRACE = Path(__file__).with_name("cost_inventory_trace.py")
GATE_REVISIONS = ("efcfa4651e02147a59ee2e485d077b1b53cde556", "2d74dd282db2c6c0db9cca7954f4c87803626615")
CASES = ("fleet", "bots", "running", "scoped", "scoped_running")
STATES = ("ready", "absent", "unknown")
ERRORS = ("unavailable", "timeout", "not_found", "conflict", "release_mismatch",
          "invalid_argument", "internal_error")


def checked(value):
    if not value:
        raise ValueError("invalid inventory benchmark input")


def workload(spec):
    """One synthetic roster for both arms. Row ordinals identify misses privately."""
    checked(spec["case"] in CASES and spec["load"] in ("quiet", "loaded"))
    checked(spec["transport"] in ("local", "fresh", "reused") and spec["machine"] in ("mac", "pi"))
    checked(spec["mode"] in ("score", "screen", "profile", "fault"))
    checked(len(spec["arms"]) == 2 and len(spec["fleets"]) >= 2)
    if spec["mode"] == "screen":
        checked(spec["transport"] == "local")
        checked(tuple(a["revision"] for a in spec["arms"]) == GATE_REVISIONS)
    for arm in spec["arms"]:
        checked(re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", arm["revision"]))
        checked(re.fullmatch("[0-9a-f]{64}", arm["fingerprint"]))
        if spec["transport"] != "local":
            validate_host_label(arm["host"])
            if spec["mode"] == "profile":
                checked(validate_host_label(arm["trace_host"]) != arm["host"])
        else:
            checked("host" not in arm)
    scope = spec["scope"] if spec["case"].startswith("scoped") else None
    if spec["case"].startswith("scoped"):
        checked(scope in spec["fleets"])
    rows = []
    for fleet, entry in sorted(spec["fleets"].items()):
        manager, bots = entry["manager"], entry["sessions"]
        checked(manager in bots and all(v in STATES for v in bots.values()))
        if scope is not None and fleet != scope:
            continue
        if spec["case"] == "fleet":
            rows.append((fleet, manager, len(bots)))
        else:
            rows.extend((fleet, name, "manager" if name == manager else "worker", state)
                        for name, state in sorted(bots.items()))
    counts = Counter(row[-1] for row in rows)
    running = spec["case"].endswith("running")
    if spec["case"] != "fleet":
        checked(counts["ready"] and (counts["absent"] or spec["mode"] == "fault"))
        checked(bool(counts["unknown"]) == (spec["mode"] == "fault"))
    else:
        checked(spec["mode"] != "fault")
    args = ["--json"]
    if scope is not None:
        checked(isinstance(scope, str) and not scope.startswith("-"))
        args.extend(["--fleet", scope])
    args.extend(["fleet" if spec["case"] == "fleet" else "bot", "list"])
    if running:
        args.append("--running")
    coverage = {"declared": len(rows), **{s: counts[s] for s in STATES}}
    return args, [r for r in rows if not running or r[-1] == "ready"], coverage


def _complete_bot_details(item):
    """Check the remaining directory fields without including them in the report."""
    try:
        display, activity, beat = item["display_name"], item["activity"], item["last_heartbeat"]
        return (isinstance(display, str) and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", display)
                and isinstance(activity, str) and activity.isprintable()
                and (beat is None or isinstance(beat, str)
                     and datetime.fromisoformat(beat.replace("Z", "+00:00")).tzinfo is not None))
    except (KeyError, ValueError):
        return False


def assess(raw, rc, arm, expected, seen):
    """Compare the complete ordered identity/state vector as well as the counts."""
    args, rows, coverage = expected
    command = "fleet.list" if args[-2:] == ["fleet", "list"] else "bot.list"
    result = {"identity": False, "rows": 0, "missing": list(range(1, len(rows) + 1)),
              "errors": [], "exit": rc}
    errors = result["errors"]
    try:
        checked(len(raw) <= OUTPUT_LIMIT)
        frame = json.loads(raw, object_pairs_hook=unique_object)
        checked(type(frame["schema_version"]) is int and frame["schema_version"] == 1
                and frame["command"] == command)
        partial = coverage["unknown"] > 0
        if frame["ok"] is not True:
            code = frame["error"]["code"]
            result["refusal"] = code if code in ERRORS else "other"
        if (rc != (6 if partial else 0) or frame["ok"] is not (not partial)
                or (result.get("refusal") != "unavailable" if partial else frame["error"] is not None)):
            errors.append("status")
        data = frame["data"]
        checked(type(data["directory_version"]) is int and data["directory_version"] == 1
                and data["source"] == "committed" and isinstance(data["items"], list))
        stamp = datetime.fromisoformat(data["observed_at"].replace("Z", "+00:00"))
        if not stamp.tzinfo or stamp in seen:
            errors.append("freshness")
        seen.add(stamp)
        items = data["items"]
        if (data["source_revision"] != arm["revision"] or data["config_fingerprint"] != arm["fingerprint"]
                or any(i["host"] != arm.get("host", "local") for i in items)):
            errors.append("publication")
        if command == "fleet.list":
            checked(all(type(i["bot_count"]) is int for i in items))
            actual = [(i["fleet"], i["manager"], i["bot_count"]) for i in items]
        else:
            actual = [(i["fleet"], i["bot_id"], i["role"], i["session"]) for i in items]
            counts = data["coverage"]
            checked(all(type(counts[key]) is int and 0 <= counts[key] <= OUTPUT_LIMIT for key in coverage))
            result["coverage"] = {key: counts[key] for key in coverage}
            if result["coverage"] != coverage:
                errors.append("coverage")
            if any(i["observed_at"] != data["observed_at"] for i in items):
                errors.append("freshness")
            if data["warnings"] != []:
                errors.append("warnings")
            if not all(_complete_bot_details(item) for item in items):
                errors.append("row_details")
        result["rows"] = len(actual)
        present = set(actual)
        result["missing"] = [n for n, row in enumerate(rows, 1) if row not in present]
        result["identity"] = actual == rows and "publication" not in errors
        if actual != rows:
            errors.append("rows")
    except (ValueError, AttributeError, KeyError, TypeError, RecursionError, OverflowError):
        errors.append("invalid_result")
    return result


def environment(home, scratch):
    env = {"HOME": str(home), "TMPDIR": str(scratch), "LANG": "C.UTF-8",
           "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PLANE_EMIT_DISABLED": "1"}
    if sys.platform == "linux":
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    return env


def transport_check(transport, arm, env):
    """Require direct-only or master-only aliases. Never parse SSH diagnostics."""
    if transport == "local":
        return True
    try:
        route = load_hosts(Path(env["HOME"]) / ".config/claudlobby/hosts.yaml")[arm["host"]]
        def ssh(*options):
            return subprocess.run(["ssh", *options, "--", route.ssh], env=env, timeout=5,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, check=True, text=True)
        settings = dict(line.split(" ", 1) for line in ssh("-G", "-T").stdout.splitlines() if " " in line)
        socket = settings.get("controlpath", "none")
        if settings.get("controlmaster") not in ("false", "no"):
            return False
        if transport == "fresh":
            return all(settings.get(key, "none") == "none"
                       for key in ("controlpath", "proxycommand", "proxyjump"))
        # With no way to open a new connection, success needs the dedicated
        # master. Verify the same live socket around each measured process.
        if settings.get("proxycommand") not in ("false", "/usr/bin/false", "/bin/false"):
            return False
        ssh("-O", "check")
        path = Path(socket)
        if path.is_absolute() and path.is_socket():
            stat = path.stat()
            return (stat.st_dev, stat.st_ino)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        pass
    return False


def _capture(proc, deadline):
    """Read at most the directory limit plus one byte under the original deadline."""
    raw = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while len(raw) <= OUTPUT_LIMIT:
            remaining = (deadline - perf_counter_ns()) / 1e9
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(proc.stdout.fileno(), min(65536, OUTPUT_LIMIT + 1 - len(raw)))
            if not chunk:
                rc = proc.wait(timeout=max(0, (deadline - perf_counter_ns()) / 1e9))
                return rc, bytes(raw)
            raw.extend(chunk)
    return "oversize", b""


def measure(argv, env, cwd, timeout=20):
    """Time a fresh process through output EOF and exit, before any analysis."""
    start = perf_counter_ns()
    try:
        with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                rc, raw = _capture(proc, start + timeout * 1_000_000_000)
            finally:
                if proc.poll() is None:
                    proc.kill()  # the context manager reaps this child before timing ends
    except (TimeoutError, subprocess.TimeoutExpired):
        rc, raw = "timeout", b""
    except OSError:
        rc, raw = "launch", b""
    return perf_counter_ns() - start, rc, raw


def sample(arm, expected, transport, seen, trace=False, control=False):
    install = read_installation(Path(arm["install"]))
    checked(install.cli.resolve(strict=True) == install.cli)
    home = Path(arm["home"])
    checked(home.is_absolute() and home.is_dir())
    args = ["gate"] if control else expected[0]
    if transport != "local":
        if trace:
            arm = {**arm, "host": arm["trace_host"]}
        args = ["--host", arm["host"], *args]
    with TemporaryDirectory() as scratch:
        env = environment(home, scratch)
        side = Path(scratch) / "timings.json"
        argv = [install.cli, *args]
        if trace:
            argv = [install.environment / "bin/python", "-I", "-B", TRACE, install.cli, side, *args]
        before = transport_check(transport, arm, env)
        if before:
            duration, rc, raw = measure(argv, env, install.data_root)
        else:
            duration, rc, raw = None, "unverified", b""
        result = {"exit": rc, "errors": []} if control else assess(raw, rc, arm, expected, seen)
        result["wall_ms"] = duration / 1e6 if duration is not None else None
        if not before or before != transport_check(transport, arm, env):
            result["errors"].append("transport")
        if trace:
            if not side.is_file() or side.stat().st_size > 4096:
                result["errors"].append("no_trace")
            else:
                result["timings"] = json.loads(side.read_bytes())
            counts = result.get("timings", {}).get("calls", {})
            if control:
                if rc or not counts.get("gate") or not counts.get("catalog_initial"):
                    result["errors"].append("positive_control")
            elif not counts.get("parser") or not counts.get("ssh" if transport != "local" else "publication"):
                result["errors"].append("incomplete_trace")
        return result


def summary(samples, *, scored, warm):
    values = sorted(row["wall_ms"] for row in samples if row["wall_ms"] is not None)
    failures = sum(bool(row["errors"]) for row in samples)
    stats = {"n": len(samples), "timed": len(values), "failures": failures,
             "median_ms": median(values) if values else None, "max_ms": max(values, default=None)}
    if scored:
        stats["p95_ms"] = values[math.ceil(.95 * len(values)) - 1] if values else None
        stats["target"] = ("unscored" if not warm else "missed" if failures or
                           stats["p95_ms"] is None or stats["p95_ms"] > 2000 else "met")
    return stats


def difference(left, right):
    if left["errors"] or right["errors"]:
        return None
    return left["wall_ms"] - right["wall_ms"]


def run(spec, expected, private=None):
    mode = spec["mode"]
    scored = mode == "score"
    warm = spec["transport"] != "fresh"
    seen = [set(), set()]
    failed = False
    gate = 0
    rows = [[], []]
    tags = {"table": "inventory", "version": 1, **{k: spec[k] for k in
            ("machine", "case", "transport", "load", "mode")}}

    def emit(**fields):
        print(json.dumps({**tags, **fields}, allow_nan=False, sort_keys=True), flush=True)

    def read(index, **metadata):
        nonlocal failed, gate
        control = metadata["kind"] == "control"
        trace = control or metadata["kind"] == "trace"
        try:
            row = sample(spec["arms"][index], expected, spec["transport"], seen[index], trace, control)
        except (KeyError, OSError, ValueError, TypeError, RecursionError):
            row = {"errors": ["instrument"], "wall_ms": None}
        timings = row.pop("timings", None)
        if timings is not None:
            print(json.dumps({**tags, "arm": "AB"[index], **metadata, **timings}),
                  file=private, flush=True)
            if not control:
                gate += timings["calls"].get("gate", 0)
        failed |= bool(row["errors"])
        emit(arm="AB"[index], **metadata, **row)
        return row

    for index in range(2):
        read(index, kind="first")
        if mode == "screen":
            read(index, kind="control")
    savings = []
    for number in range(2 if scored or mode == "profile" else 1):
        deltas = []
        for pair in range(15 if scored else 1 if mode == "fault" else 5):
            order = (0, 1) if (number + pair) % 2 == 0 else (1, 0)
            info = {"round": number + 1, "pair": pair + 1}
            for index in order:
                row = read(index, **info, kind="ordinary")
                rows[index].append(row)
            delta = difference(rows[0][-1], rows[1][-1])
            if delta is not None:
                deltas.append(delta)
            emit(**info, kind="pair", saving_ms=delta)
            if mode in ("screen", "profile"):
                for index in order:
                    traced = read(index, **info, kind="trace")
                    emit(**info, arm="AB"[index], kind="overhead",
                         difference_ms=difference(traced, rows[index][-1]))
        saving = median(deltas) if deltas else None
        emit(kind="round", round=number + 1, valid_pairs=len(deltas), median_saving_ms=saving)
        savings.append(saving)
    stats = [summary(arm, scored=scored, warm=warm) for arm in rows]
    emit(kind="summary", A=stats[0], B=stats[1], valid=not failed,
         paired_threshold=not failed and all(s >= 100 for s in savings) if scored else None,
         gate_screen=("invalid" if failed else "observed" if gate else "no_demonstrated_effect")
         if mode == "screen" else None)
    return int(failed or any(s.get("target") == "missed" for s in stats))


def benchmark(path):
    try:
        spec = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
        expected = workload(spec)
        if spec["mode"] in ("screen", "profile"):
            fd = os.open(spec["timings"], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as private:
                return run(spec, expected, private)
        return run(spec, expected)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        print("Invalid inventory scenario. Check the private fixture and workload.", file=sys.stderr)
        return 2
