"""Current installation evidence for a read-only managed update forecast.

Only the installed application runs. A current declaration comparison is not
a comparison of effective settings, and local Git objects do not prove what
the prepared remote would return. No result here can authorize an update.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import time

from .command_result import CommandFailure
from .commands.operator_context import _read_operator_context
from .git_update import (_FORECAST_MARKS, UpdateError, _digest, _git_tool, _lock_bytes, _pending,
                         _record_stamp, _remaining, prepared_source, read_update)
from .paths import _iter_fleet_dirs
from .resources import get_resources
from .stop_record import stop_evidence
from .supervision_inventory import Adapter, _catalog, _moved, read_bounded_regular, read_settled


def inspect_target(installation, head, requested, deadline):
    """Inspect exact local commits only. Never resolve the prepared remote."""
    # Admit the managed Git profile once for this local read batch. The
    # coordinator independently revalidates the checkout after the batch.
    git = _git_tool(installation, deadline=deadline)
    try:
        receipt = prepared_source(installation)
        revision = receipt["revision"]
        if (git("merge-base", "--is-ancestor", revision, head, check=False).returncode
                or _digest(_lock_bytes(installation, revision, "requirements-runtime.lock",
                                       inspect_git=git)) != receipt["lock_sha256"]):
            return "unknown", "unknown", ["preparation_unverified"]
    except UpdateError:
        return "unknown", "unknown", ["preparation_unverified"]
    if len(head) != len(requested):
        return "unknown", "unknown", ["target_format_mismatch"]
    kind = git("cat-file", "-t", requested, check=False)
    if kind.returncode:
        return "unknown", "unknown", ["target_unavailable_locally"]
    if kind.stdout.strip() != b"commit":
        return "unknown", "unknown", ["target_not_commit"]
    ancestry = git("merge-base", "--is-ancestor", head, requested, check=False)
    if ancestry.returncode:
        return "local", "unknown", ["not_fast_forward" if ancestry.returncode == 1 else "ancestry_unknown"]
    try:
        current, target = (_lock_bytes(installation, revision, "requirements-runtime.lock", inspect_git=git)
                           for revision in (head, requested))
    except UpdateError:
        return "local", "unknown", ["dependency_lock_unverified"]
    return "local", "unchanged" if current == target else "changed", []


def _compare(path, published):
    """Keep transient stamps private, including when two different edits both read 'changed'."""
    try:
        if path.resolve() != path:
            return "unavailable", None
        info, content = read_bounded_regular(path, 4 * 1024 * 1024)
    except FileNotFoundError:
        return ("absent" if published is None else "missing"), None
    except (ValueError, OSError):
        return "unavailable", None
    state = "added" if published is None else "unchanged" if content == published.encode() else "changed"
    return state, (info.st_ino, info.st_ctime_ns, _digest(content))


def observe_inputs(current):
    """Compare the two frozen declarations per fleet, including project absence."""
    root = Path(current["data_root"])
    manifests = {Path(item["manifest"]) for item in current["fleets"].values()}
    local = {root / "fleet.yaml", *(directory / "fleet.yaml" for directory in _iter_fleet_dirs(root / "local"))}
    extra = {path: stamp for path in sorted(local - manifests) if (stamp := _record_stamp(path)) is not None}
    rows, stamps, blockers = [], [], []
    if extra:
        blockers.append("additional_declarations")
    for name, item in sorted(current["fleets"].items()):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
            raise UpdateError("unsafe fleet name")
        row = {"name": name}
        manifest = Path(item["manifest"])
        for key, path in (("fleet", manifest), ("projects", manifest.with_name("projects.yaml"))):
            row[key], stamp = _compare(path, item[key])
            stamps.append(stamp)
            if row[key] == "unavailable":
                blockers.append("declaration_unavailable")
            elif key == "fleet" and row[key] == "missing":
                blockers.append("missing_declaration")
            elif row[key] not in {"unchanged", "absent"}:
                blockers.append("pending_edits")
        rows.append(row)
    return rows, extra, stamps, blockers


def forecast(current, inventory):
    """Estimate current unit effects, without a checkpoint or session probe."""
    placement = current.get("supervision")
    manager, domain, _, _, _ = _catalog(inventory.catalog)
    if not placement or (manager, domain) != (placement["manager"], placement["domain"]):
        raise UpdateError("current native placement unavailable")
    stops = []
    counts = dict(total=len(inventory.units), resume_candidates=0, verified_stops=0, unknown_bots=0,
                  paused=0, disabled=0, timer_holds=0)
    for unit in inventory.units:
        if any(Path(file.path).parent != Path(placement["directory"]) for file in unit.installed):
            raise UpdateError("native placement differs")
        props = dict(unit.properties)
        active = props.get("ActiveState") == "active"
        loaded = props.get("LoadState") == "loaded"
        disabled = props.get("EnabledState", props.get("UnitFileState")) == "disabled"
        paused = props.get("UnitFileState") in {"masked-runtime", "masked"}
        counts["paused"] += paused
        counts["disabled"] += disabled
        if unit.declaration.scope == "bot":
            # A launchd launcher can exit with a healthy tmux session.
            # Enrollment is sufficient here. Readiness remains unverified.
            candidate = active and not paused and not disabled
            if manager == "Darwin":
                candidate = (props.get("EnabledState") == "enabled"
                             and props.get("ActiveState") in {"active", "inactive"})
            stop, stamp = stop_evidence(unit.declaration.working_directory)
            stops.append((unit.target, stop, stamp))
            if (stop == "recorded" and not unit.installed and props.get("ActiveState") == "inactive"
                    and props.get("LoadState") in {"not-found", "unloaded"}):
                counts["verified_stops"] += 1
            elif stop == "absent" and unit.installed and loaded and candidate:
                counts["resume_candidates"] += 1
            else:
                counts["unknown_bots"] += 1
        elif unit.installed and loaded:
            if manager == "Darwin":
                plist = plistlib.loads(unit.generated.content)
                timer = not disabled and ("StartInterval" in plist or "StartCalendarInterval" in plist)
            else:
                timer = active and unit.target.endswith(".timer")
            counts["timer_holds"] += timer
    return counts, stops


def _same_native(first, second):
    if first.catalog == second.catalog:
        return first == second
    # Ignore unrelated PID and exit churn, never a declared job restarting.
    declared = {unit.target.rsplit("/", 1)[-1] + ".plist" for unit in first.units}
    opening, closing = {}, {}
    before = _catalog(first.catalog, launchd_jobs=opening, declared=declared)
    after = _catalog(second.catalog, launchd_jobs=closing, declared=declared)
    if (before[0] != "Darwin" or before[:4] != after[:4] or before[4].keys() != after[4].keys()
            or first != replace(second, catalog=first.catalog)):
        return False
    return opening == closing


def _stamps(installation):
    state = installation.data_root / "state"
    return tuple(_record_stamp(path) for path in (
        state / "update.json", state / "config.json", installation.directory / "installation.json",
        installation.directory / "preparation.json", installation.source / ".git/HEAD"))


def summarize(installation, head, requested, inputs, deadline):
    """Add when each step ended for a test that names a marks file; unset, add nothing."""
    marks = [["enter", time.monotonic()]]

    def mark(step):
        marks.append([step, time.monotonic()])

    if not os.environ.get(_FORECAST_MARKS):
        return _summarize(installation, head, requested, inputs, deadline, mark)
    try:
        report = _summarize(installation, head, requested, inputs, deadline, mark)
    except Exception as exc:
        mark("stop_timeout" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else "stop_error")
        with suppress(OSError):
            print(json.dumps({"marks": marks}), flush=True)
        raise
    return {**report, "marks": marks}


def _summarize(installation, head, requested, inputs, deadline, mark):
    """Bracket the forecast with installed authorization and fresh observations."""
    root = installation.data_root
    header = {"plan_version": 1, "read_only": True}
    stamps = _stamps(installation)
    mark("stamps")
    package = get_resources(installation=installation, _inspection_deadline=deadline)
    mark("package")
    if package.source_revision != head:
        return {**header, "blockers": ["source_changed"]}

    def gate(until=deadline):
        _remaining(until)
        adapter = Adapter(package, batch_launchd=True, remaining=lambda: _remaining(until))
        return _read_operator_context(root, adapter=adapter)

    settle_end = min(deadline, time.monotonic() + 2.0)
    attempts = 0

    def initial_gate():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            result = gate()
        else:
            result = gate(settle_end)
            _remaining(settle_end)  # A late reply cannot establish a settled view.
        mark("gate" if attempts == 1 else "settle")
        return result

    try:
        current, inventory = read_settled(initial_gate, settle_s=min(2.0, _remaining(deadline)),
                                          pace_from_start=True)
    except (TimeoutError, subprocess.TimeoutExpired):
        if attempts < 2:
            raise
        return {**header, "blockers": ["observation_changed"]}
    except CommandFailure as exc:
        if exc.error.code == "conflict":
            blocker = "operator_required"
        elif _moved(exc) or (attempts > 1 and time.monotonic() >= settle_end):
            blocker = "observation_changed"
        else:
            blocker = "operator_evidence_unavailable"
        return {**header, "blockers": [blocker]}
    record = read_update(installation)
    mark("record")
    if _pending(record):
        if stamps != _stamps(installation):
            return {**header, "blockers": ["observation_changed"]}
        return {**header, "request_id": record["request_id"], "blockers": ["open_request"],
                "inspect": "claudlobby host update status"}

    observed = observe_inputs(current)
    fleets, extra, _, blockers = observed
    services, stops = forecast(current, inventory)
    mark("inputs")
    availability, dependencies, unresolved = inspect_target(installation, head, requested, deadline)
    mark("target")
    # Repeat the whole native read. A change across observations is unknown,
    # even if the later catalog would settle for another invocation.
    try:
        latest, native = gate()
    except CommandFailure:
        return {**header, "blockers": ["observation_changed"]}
    mark("final")
    if (latest != current or not _same_native(inventory, native)
            or (services, stops) != forecast(latest, native)
            or observed != observe_inputs(latest) or stamps != _stamps(installation)):
        return {**header, "blockers": ["observation_changed"]}
    _remaining(deadline)
    mark("checked")
    if services["unknown_bots"]:
        blockers.append("bot_state_unknown")
    if current["identities"] is None:
        blockers.append("identity_evidence_missing")
    blockers.extend([*unresolved, "remote_provenance_unverified", "effective_settings_unknown",
                     "candidate_effects_unknown"])
    return {**header, "current": head, "target": requested, "availability": availability,
            "dependency_lock": dependencies, "inputs": inputs, "scope": "current_only",
            "fleets": fleets, "additional_declarations": len(extra), "services": services,
            "unverified_inputs": ["overlays", "policy", "defaults", "environment", "generated_inputs"],
            "blockers": list(dict.fromkeys(blockers))}
