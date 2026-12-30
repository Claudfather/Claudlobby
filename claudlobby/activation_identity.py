"""Verified current identity bindings for operational fleets.

Committed Git configuration retains verified registry results.
Current reads never open Plane. Explicit registry seeding uses the canonical
committed scan, then the read-only binding owner; this module never invents IDs.
"""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from pathlib import Path
import re

from .active_config import context_from_plan, read_current_config
from .activation_state import ActivationError, ActivationRefusal
from .config_plan import RenderedConfiguration
from .operation_context import OperationContextError, _host_uid
from .plane.ids import ID_PATTERNS
from .standalone.resources import PackageResources, get_resources


def _uid(value, kind: str) -> bool:
    return isinstance(value, str) and re.fullmatch(ID_PATTERNS[kind], value) is not None


def validate_current_identity_bindings(root: Path, payload: dict, *, contexts: dict) -> None:
    """Bind recorded IDs to committed fleet inputs and the existing host, without Plane."""
    if (not isinstance(payload, dict) or set(payload) != {"schema", "host_uid", "fleets"}
            or type(payload["schema"]) is not int or payload["schema"] != 1):
        raise ActivationError("current configuration identity bindings are invalid")
    _validate_roster(root, contexts, payload)


def _validate_roster(root: Path, contexts: dict, payload: dict) -> None:
    """The host/manager/bot identity model for committed Git configuration."""
    if (not _uid(payload["host_uid"], "host") or not isinstance(payload["fleets"], dict)
            or set(payload["fleets"]) != set(contexts)):
        raise ActivationError("active identity bindings differ from the frozen fleets")
    try:
        actual_host = _host_uid(root)
    except OperationContextError as exc:
        raise ActivationError("active host identity is unavailable") from exc
    if payload["host_uid"] != actual_host:
        raise ActivationError("active identity bindings belong to another host")

    fleet_uids, actor_uids = set(), set()
    for name, context in contexts.items():
        item = payload["fleets"][name]
        if (not isinstance(item, dict) or set(item) != {"fleet_uid", "manager", "manager_uid", "bots"}
                or not _uid(item["fleet_uid"], "fleet")
                or not _uid(item["manager_uid"], "actor")
                or item["manager"] != context.fleet.manager
                or not isinstance(item["bots"], dict)
                or set(item["bots"]) != set(context.fleet.bots)
                or item["bots"].get(item["manager"]) != item["manager_uid"]
                or any(not _uid(uid, "actor") for uid in item["bots"].values())):
            raise ActivationError(f"active identity bindings differ from frozen fleet {name}")
        if item["fleet_uid"] in fleet_uids or actor_uids.intersection(item["bots"].values()):
            raise ActivationError("active identity bindings are ambiguous across fleets")
        fleet_uids.add(item["fleet_uid"])
        actor_uids.update(item["bots"].values())
    if len(actor_uids) != sum(len(item["bots"]) for item in payload["fleets"].values()):
        raise ActivationError("active bot actor identities are ambiguous")


def identity_bindings_from_registry(plan: RenderedConfiguration, registry: list[dict], *,
                                    package: PackageResources) -> dict | None:
    """Retain existing registry results against exact frozen fleet inputs; never mint.

    A computer with no team binds no identities: its committed configuration
    holds None, at its start and at every update while it has no team.
    """
    if not plan.fleets:
        if registry != []:
            raise ActivationError("candidate registry bindings do not cover the frozen fleets")
        if package.installation is None or package.installation.data_root != plan.data_root:
            raise ActivationError("current identity bindings require this data root's managed Git installation")
        return None
    if (not isinstance(registry, list) or len(registry) != len(plan.fleets)
            or any(not isinstance(row, dict) or not isinstance(row.get("fleet"), str)
                   or not isinstance(row.get("bindings"), dict)
                   or not {"host_uid", "fleet_uid", "manager_uid", "bots"} <= set(row["bindings"])
                   or not _uid(row["bindings"]["host_uid"], "host")
                   for row in registry)
            or {row["fleet"] for row in registry} != set(plan.fleets)):
        raise ActivationError("candidate registry bindings do not cover the frozen fleets")
    hosts = {row["bindings"]["host_uid"] for row in registry}
    if len(hosts) != 1:
        raise ActivationError("candidate registry bindings disagree on the host")
    contexts = {name: context_from_plan(plan, name, package=package) for name in plan.fleets}
    payload = {
        "schema": 1, "host_uid": hosts.pop(),
        "fleets": {row["fleet"]: {
            "fleet_uid": row["bindings"]["fleet_uid"],
            "manager": contexts[row["fleet"]].fleet.manager,
            "manager_uid": row["bindings"]["manager_uid"],
            "bots": row["bindings"]["bots"],
        } for row in registry},
    }
    if package.installation is None or package.installation.data_root != plan.data_root:
        raise ActivationError("current identity bindings require this data root's managed Git installation")
    validate_current_identity_bindings(plan.data_root, payload, contexts=contexts)
    return payload


def registry_scan_refusal(contexts, adding=None) -> str | None:
    """Collect every opt-out/unavailable reason before recording or stopping anything."""
    from .plane.registry_emit import activation_scan_refusal
    reasons = (activation_scan_refusal(context.paths, context.fleet, adding=adding) for context in contexts)
    return "; ".join(dict.fromkeys(reason for reason in reasons if reason)) or None


def preflight_registry_scan(contexts, *, approved=False, adding=None) -> None:
    """Refuse a required registry scan before its first effect.

    Once the update is ``approved``, only this process's environment still can: its switches are
    the approved ones, whatever the .env levels say by now. ``adding`` ("team" or "bot") is the
    addition that a refusal clears, for the way on it names.
    """
    from .plane.registry_emit import process_scan_refusal
    contexts = tuple(contexts)
    if not approved:
        reason = registry_scan_refusal(contexts, adding)
    else:
        reason = process_scan_refusal() if contexts else None  # no team, no scan to refuse
    if reason:
        raise ActivationRefusal(reason)


def _registry_scan(context):
    from .plane.registry_emit import run_generate_scan
    return run_generate_scan(context.paths, context.fleet, require_commit=True)


def _registry_bindings(context) -> dict:
    """Project the canonical existing identity reader's result for one frozen fleet."""
    from .operation_context import bind_task_context
    bound = bind_task_context(context, origin=replace(context, bot_id=context.fleet.manager))
    return {"host_uid": bound.host_uid, "fleet_uid": bound.fleet_uid, "manager_uid": bound.caller.uid,
            "bots": {bot: actor.uid for bot, actor in bound.bots.items()}}


def scan_registry(plan: RenderedConfiguration, *, package: PackageResources,
                  contexts=None, fleets=None) -> list[dict]:
    """Seed the frozen roster through committed scans and bind its canonical IDs.

    Schema/recorder initialization and mutation admission belong to the caller.
    A partial or unknown scan keeps its original exception and receipt evidence;
    this owner never retries it or publishes a current configuration.

    ``fleets`` names the only teams to scan: the ones an addition brings or an update changed. The
    others keep the entries they have, and an addition binds the whole roster from the registry.
    """
    # An empty roster is a scan with nothing to scan (a computer with no team).
    if len(set(plan.fleets)) != len(plan.fleets):
        raise ActivationError("candidate registry requires an unambiguous frozen fleet roster")
    if package.installation is None or package.installation.data_root != plan.data_root:
        raise ActivationError("current identity bindings belong to another data root")
    names = plan.fleets if fleets is None else fleets
    if not set(names) <= set(plan.fleets):
        raise ActivationError("candidate registry scan names a team outside the frozen fleets")
    frozen = tuple(context_from_plan(plan, name, package=package) for name in sorted(names))
    if contexts is not None and tuple(contexts) != frozen:
        raise ActivationError("candidate registry contexts differ from the frozen fleets")
    preflight_registry_scan(frozen, approved=True)
    rows = []
    for context in frozen:
        result = _registry_scan(context)
        if (not isinstance(result, dict) or result.get("complete") is not True
                or result.get("recording") != "committed"):
            raise ActivationError("candidate registry scan is disabled, incomplete or uncommitted")
        try:
            bindings = _registry_bindings(context)
        except OperationContextError as exc:
            raise ActivationError("candidate registry identity binding failed") from exc
        rows.append({"fleet": context.fleet.name, "scan": result, "bindings": bindings})
    if fleets is None:
        identity_bindings_from_registry(plan, rows, package=package)
    return rows


def registry_rows_behind(plan: RenderedConfiguration, fleet: str, *,
                         package: PackageResources) -> set[tuple[str, str]] | None:
    """The rows, by kind and name, that a scan of this team would bring up to date with the published plan. Reads only.

    They are the team's own (the team, its bots, its projects, its library overlay) and those that another team's
    scan can cover too: this computer, the shared library and the team's vault. Empty: the registry agrees, as
    `plane registry --verify` compares it. None: the team's recording is switched off, in this process's
    environment or in the `.env` levels as the plan found them. A line changed since is the next update's (#3401).
    """
    from contextlib import closing
    from .plane.db import connect_ro, db_file
    from .plane.ids import read_host_uid
    from .plane.registry_emit import assemble_entities, process_scan_refusal
    from .plane.registry_read import verify_current
    switches = plan.effects["switches"]["fleets"][fleet]
    if process_scan_refusal() or switches.get("PLANE_EMIT_ENABLED") == "0" or switches.get("PLANE_EMIT_DISABLED") == "1":
        return None
    context = context_from_plan(plan, fleet, package=package)
    entities, _ = assemble_entities(context.paths, context.fleet, None)  # the vault's revision isn't compared
    with closing(connect_ro(db_file(plan.data_root))) as conn:
        report = verify_current(conn, entities, fleet=fleet, host_uid=read_host_uid(plan.data_root / "state"))
    return {*report.drifted, *report.missing_from_db, *report.missing_from_estate}


def read_registry_identity_bindings(plan: RenderedConfiguration, *, package: PackageResources) -> dict | None:
    """Read already registered identities for frozen fleets; no scan, repair or write."""
    rows = []
    for name in plan.fleets:
        context = context_from_plan(plan, name, package=package)
        try:
            bindings = _registry_bindings(context)
        except OperationContextError as exc:
            raise ActivationError("existing Plane registry identity bindings are unavailable") from exc
        rows.append({"fleet": name, "bindings": bindings})
    return identity_bindings_from_registry(plan, rows, package=package)


def require_registered(plan: RenderedConfiguration, identities: dict | None, *, package: PackageResources,
                       added: dict | None = None) -> None:
    """The registry still names every committed team and bot as ``identities`` does. Reads only.
    ``added`` is the bot an addition brings (``git_update.added_bot``), which it can't name yet. Where that one runs its team
    from then on, the registry still has the lead that ``was``.

    An addition reads this before anything stops, so a registry that lost a name refuses it there."""
    for name, committed in (identities or {"fleets": {}})["fleets"].items():
        context = context_from_plan(plan, name, package=package)
        if added is not None and added["fleet"] == name:
            team = copy(context.fleet)
            team.bots = {bot: item for bot, item in team.bots.items() if bot != added["name"]}
            team.manager = added.get("was", team.manager)
            context = replace(context, fleet=team)
        try:
            bindings = _registry_bindings(context)
        except OperationContextError as exc:
            raise ActivationError("existing Plane registry identity bindings are unavailable") from exc
        if (bindings["host_uid"] != identities["host_uid"] or committed != {
                "fleet_uid": bindings["fleet_uid"], "manager": context.fleet.manager,
                "manager_uid": bindings["manager_uid"], "bots": bindings["bots"]}):
            raise ActivationError(f"the registry no longer matches team {name}")


def read_current_identity_bindings(root: Path, fleet: str, *,
                                   package: PackageResources | None = None) -> dict:
    """Read one committed fleet binding without Plane; mutation admission is separate."""
    package = package if package is not None else get_resources()
    if package.installation is None:
        raise ActivationError("current identity bindings require a managed Git installation")
    snapshot = read_current_config(root, installation=package.installation, revision=package.source_revision)
    payload = snapshot["identities"]
    if payload is None:
        raise ActivationError("current configuration identities are not initialized; no action authority")
    return _fleet_bindings(payload, fleet)


def _fleet_bindings(payload, fleet):
    if fleet not in payload["fleets"]:
        raise ActivationError("requested fleet is not in the committed identity bindings")
    item = payload["fleets"][fleet]
    return {"host_uid": payload["host_uid"], "fleet_uid": item["fleet_uid"],
            "manager": item["manager"], "manager_uid": item["manager_uid"],
            "bots": dict(item["bots"])}
