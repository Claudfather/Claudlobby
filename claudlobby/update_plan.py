"""Current installation evidence for a read-only managed update forecast.

Only the installed application runs. A current declaration comparison is not
a comparison of effective settings, and local Git objects do not prove what
the prepared remote would return. No result here can authorize an update.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import re
import time

from .command_result import CommandFailure
from .commands.operator_context import _read_operator_context
from .git_update import (UpdateError, _digest, _git, _inspection_git, _lock_bytes, _pending,
                         _preparation_receipt, _record_stamp, _remaining, read_update)
from .paths import _iter_fleet_dirs
from .resources import get_resources
from .stop_record import _BY, check_reason, record_path
from .supervision_inventory import Adapter, _catalog, read_bounded_regular, read_settled


def inspect_target(installation, head, requested, deadline):
    """Inspect exact local commits only. Never resolve the prepared remote."""
    try:
        _preparation_receipt(installation, head, deadline=deadline)
    except UpdateError:
        return "unknown", "unknown", ["preparation_unverified"]
    if len(head) != len(requested):
        return "unknown", "unknown", ["target_format_mismatch"]
    kind = _git(installation, "cat-file", "-t", requested, check=False, deadline=deadline)
    if kind.returncode:
        return "unknown", "unknown", ["target_unavailable_locally"]
    if kind.stdout.strip() != b"commit":
        return "unknown", "unknown", ["target_not_commit"]
    ancestry = _git(installation, "merge-base", "--is-ancestor", head, requested, check=False, deadline=deadline)
    if ancestry.returncode:
        return "local", "unknown", ["not_fast_forward" if ancestry.returncode == 1 else "ancestry_unknown"]
    try:
        current, target = (_lock_bytes(installation, revision, "requirements-runtime.lock", deadline=deadline)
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


def _stop(bot):
    path = record_path(bot)
    if path.resolve() != path:
        return "unknown"
    try:
        info, raw = read_bounded_regular(path, 16384)
        stop = json.loads(raw)
        if (info.st_uid != os.getuid() or not isinstance(stop, dict)
                or set(stop) != {"by", "request_id", "stopped_epoch", "stopped_at", "reason"}
                or not isinstance(stop["by"], str) or not _BY.fullmatch(stop["by"])
                or not isinstance(stop["request_id"], str) or not stop["request_id"]
                or type(stop["stopped_epoch"]) is not int or stop["stopped_epoch"] < 0
                or stop["stopped_at"] != time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stop["stopped_epoch"]))):
            return "unknown"
        check_reason(stop["reason"])
    except FileNotFoundError:
        return "absent"
    except (ValueError, OSError, OverflowError):
        return "unknown"
    return "recorded"


def forecast(current, inventory):
    """Estimate current unit effects, without a checkpoint or session probe."""
    placement = current.get("supervision")
    manager, domain, _, _, _ = _catalog(inventory.catalog)
    if not placement or (manager, domain) != (placement["manager"], placement["domain"]):
        raise UpdateError("current native placement unavailable")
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
            stop = _stop(unit.declaration.working_directory)
            if (stop == "recorded" and not unit.installed and props.get("ActiveState") == "inactive"
                    and props.get("LoadState") in {"not-found", "unloaded"}):
                counts["verified_stops"] += 1
            elif stop == "absent" and unit.installed and loaded and active and not paused and not disabled:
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
    return counts


def _stamps(installation):
    state = installation.data_root / "state"
    return tuple(_record_stamp(path) for path in (
        state / "update.json", state / "config.json", installation.directory / "installation.json",
        installation.directory / "preparation.json", installation.source / ".git/HEAD"))


def summarize(installation, head, requested, inputs, deadline):
    """Bracket the forecast with installed authorization and fresh observations."""
    root = installation.data_root
    header = {"plan_version": 1, "read_only": True}
    stamps = _stamps(installation)
    package = get_resources(installation=installation, _run_git=_inspection_git(installation, deadline))
    if package.source_revision != head:
        return {**header, "blockers": ["source_changed"]}

    def run(command, *, timeout, **kwargs):
        return Adapter._run(command, timeout=min(timeout, _remaining(deadline)), **kwargs)

    def gate():
        return _read_operator_context(root, adapter=Adapter(package, runner=run))

    try:
        current, inventory = read_settled(gate, settle_s=min(2.0, _remaining(deadline)))
    except CommandFailure as exc:
        blocker = "operator_required" if exc.error.code == "conflict" else "operator_evidence_unavailable"
        return {**header, "blockers": [blocker]}
    record = read_update(installation)
    if _pending(record):
        if stamps != _stamps(installation):
            return {**header, "blockers": ["observation_changed"]}
        return {**header, "request_id": record["request_id"], "blockers": ["open_request"],
                "inspect": "claudlobby host update status"}

    observed = observe_inputs(current)
    fleets, extra, _, blockers = observed
    services = forecast(current, inventory)
    availability, dependencies, unresolved = inspect_target(installation, head, requested, deadline)
    # Repeat the whole native read. A change across observations is unknown,
    # even if the later catalog would settle for another invocation.
    try:
        latest, native = gate()
    except CommandFailure:
        return {**header, "blockers": ["observation_changed"]}
    if (latest != current or native != inventory or services != forecast(latest, native)
            or observed != observe_inputs(latest) or stamps != _stamps(installation)):
        return {**header, "blockers": ["observation_changed"]}
    _remaining(deadline)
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
