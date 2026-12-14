"""Edit a team or member mission through the managed configuration updater."""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
import stat
import subprocess
from uuid import uuid4

import yaml

from .active_config import read_current_config
from .config import load_fleet_snapshot
from .git_update import (
    ENGINEER, MissionConflict, UpdateError, UpdateStore, _canonical_request_id, _digest,
    _dispatch_locked, _plain, _prepare_update_locked, _run_dispatched,
    mission_receipt as _receipt, mission_target, mission_target_fields, public_mission_outcome,
    valid_mission_target,
)
from .paths import Paths


class MissionError(ValueError):
    """A bounded explanation suitable for the CLI and an admitted owner."""


class MissionReceiptMissing(MissionError):
    """The supplied operation has no receipt for this fleet."""


def _key(node, name):
    if not isinstance(node, yaml.MappingNode):
        raise MissionError("The selected mission needs its own mapping in the team declaration.")
    matches = [value for key, value in node.value if key.value == name]
    if len(matches) > 1:
        raise MissionError("The team declaration contains a duplicate setting.")
    return next(iter(matches), None)


def _member(target):
    if not valid_mission_target(target):
        raise MissionError("Select the team or an existing team member.")
    return None if target == "team" else target.removeprefix("bot:")


def _mission(team, member):
    if member is None:
        return team.mission or ""
    if member not in team.bots:
        raise MissionError("Select the team or an existing member from this team's roster.")
    return team.bots[member].mission or ""


def replace_mission(content, mission, target=ENGINEER):
    """Splice only the named scalar and prove the parsed result changed only that field."""
    return _splice_mission(content, mission, _member(target))


def _splice_mission(content, mission, member):
    if (not isinstance(mission, str) or not mission.strip() or len(mission) > 2000
            or not mission.isprintable() or len(mission.splitlines()) != 1):
        raise MissionError("Enter a single paragraph of up to 2000 printable characters.")
    try:
        text = content.decode()
        keys = ("fleet",) if member is None else ("fleet", "bots", member)
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        # Copy only the selected branch so a shared YAML alias cannot change a sibling.
        expected = yaml.safe_load(text)
        parent = expected
        for key in keys:
            node = _key(node, key)
            parent[key] = dict(parent[key])
            parent = parent[key]
        parent["mission"] = mission
        scalar = _key(node, "mission")
        quoted = json.dumps(mission, ensure_ascii=False)
        if scalar is not None:
            if not isinstance(scalar, yaml.ScalarNode):
                raise MissionError("The mission must be a text field.")
            start, end = scalar.start_mark.index, scalar.end_mark.index
            replacement = (" " if start == end and text[start - 1] == ":" else "") + quoted
            if text[start:end].endswith("\n"):
                replacement += "\r\n" if text[start:end].endswith("\r\n") else "\n"
        elif node.flow_style:
            start = end = node.value[0][0].start_mark.index if node.value else node.end_mark.index - 1
            replacement = "mission: " + quoted + (", " if node.value else "")
        else:
            start = end = node.value[0][0].start_mark.index
            newline = "\r\n" if "\r\n" in text else "\n"
            replacement = "mission: " + quoted + newline + " " * node.value[0][0].start_mark.column
        result = text[:start] + replacement + text[end:]
        if yaml.safe_load(result) == expected:
            return result.encode()
    except (yaml.YAMLError, KeyError, IndexError, TypeError, UnicodeError, RecursionError):
        pass
    raise MissionError("The mission cannot be edited without changing another authored setting.")


def _selected(package, fleet):
    installation = package.installation
    if installation is None or not isinstance(fleet, str):
        raise MissionError("Select a launched team in its managed installation.")
    snapshot = read_current_config(installation.data_root, installation=installation, revision=package.source_revision)
    item = snapshot["fleets"].get(fleet)
    if item is None:
        raise MissionError("The selected team is not launched here.")
    path = _plain(Path(item["manifest"]))
    # A workspace grant is authority over the host's team, never a package seed
    # or a declaration supplied by an external vault.
    root = installation.data_root
    if path != root / "fleet.yaml" and not path.is_relative_to(root / "local"):
        raise MissionError("This declaration is owned outside the host data root.")
    return snapshot, path


def _load(path, content, projects):
    source = projects.encode() if projects is not None else None
    fleet, _ = load_fleet_snapshot(path, content, source)
    return fleet


def _authored(path):
    if _plain(path).is_file():
        return path.read_bytes()
    raise MissionError("The team declaration is unavailable.")


def read_mission(package, fleet, target=None):
    snapshot, path = _selected(package, fleet)
    team = _load(path, _authored(path), snapshot["fleets"][fleet]["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    targets = ["team", *("bot:" + name for name in sorted(team.bots))]
    selected = target if target is not None else (ENGINEER if ENGINEER in targets else "team")
    return {"mission": _mission(team, _member(selected)), "target": selected, "targets": targets}


def _id(value):
    if _canonical_request_id(value):
        return value
    raise MissionError("Select the original operation.")


def _instruction_digest(hashes):
    # One recipient uses the original file digest, shared edits bind the entire set.
    if len(hashes) == 1:
        return next(iter(hashes.values()))
    return _digest(json.dumps(hashes, sort_keys=True).encode())


def _review_inputs(package, fleet):
    snapshot, path = _selected(package, fleet)
    content = _authored(path)
    for name, member in snapshot["fleets"].items():
        source = _plain(Path(member["manifest"]))
        declared = content if name == fleet else _authored(source)
        projects = _plain(source.with_name("projects.yaml"))
        present = projects.read_bytes() if projects.exists() else None
        if declared != member["fleet"].encode() or present != (
                member["projects"].encode() if member["projects"] is not None else None):
            raise MissionError("The host has unpublished edits. Review those edits before recomposing.")
    return snapshot, path, content


def _renders_mission(proposed, mission, probe, name, paths):
    if probe is None:
        return mission in proposed
    from .composer import compose_claude_md

    marker, team = probe
    marked = compose_claude_md(team.bots[name], team, paths)
    if len(marked) != len(proposed) or marked == proposed:
        return False
    # Only substitute where the two renders differ. Literal copies of the probe
    # elsewhere in the template (especially for short missions) stay untouched.
    index = 0
    while index < len(marked):
        if marked[index] == proposed[index]:
            index += 1
        elif marked.startswith(marker, index) and proposed.startswith(mission, index):
            index += len(marker)
        else:
            return False
    return True


def _review(package, fleet, mission, request_id, authority, target):
    from .composer import compose_claude_md

    snapshot, path, content = _review_inputs(package, fleet)
    item = snapshot["fleets"][fleet]
    current_team = _load(path, content, item["projects"])
    member = _member(target)
    old = _mission(current_team, member)
    updated = _splice_mission(content, mission, member)
    new = _load(path, updated, item["projects"])
    if new.name != fleet:
        raise MissionError("The selected team declaration changed.")
    root = package.installation.data_root
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    hashes, affected = {}, []
    changed = old != mission
    recipients = sorted(current_team.bots) if member is None else [member]
    # A custom template can show the proposed words without reading this field.
    # Verify its substitution with a distinct in-memory value, never published.
    probe = None
    if (paths.overlay_templates / "claude.md.j2").is_file():
        # Same length, distinct first character, stable across case transformations.
        marker = ("^" if mission.startswith("~") else "~") * len(mission)
        probe = (marker, _load(path, _splice_mission(content, marker, member), item["projects"]))
    for name in recipients:
        prior = compose_claude_md(current_team.bots[name], current_team, paths)
        output = str(paths.bot_runtime(name) / "CLAUDE.md")
        if _digest(prior.encode()) != published.get(output, {}).get("sha256"):
            raise MissionError("The team has unpublished instruction changes. Review those before recomposing.")
        proposed = compose_claude_md(new.bots[name], new, paths)
        if not _renders_mission(proposed, mission, probe, name, paths):
            raise MissionError("The selected template does not render the proposed mission.")
        hashes[name] = _digest(proposed.encode())
        if prior != proposed:
            affected.append(f"{fleet}/{name}")
    restart = sorted({f"{unit['fleet']}/{unit['bot']}" for unit in snapshot["units"]
                      if unit["scope"] == "bot" and unit["enroll"]}) if changed else []
    intent = {"target": target, "fleet": fleet, "snapshot": snapshot["fingerprint"], "mission": mission,
              "source": _digest(content), "proposed": _digest(updated),
              "instructions": _instruction_digest(hashes), "authority": authority}
    review = _digest(json.dumps([request_id, intent], sort_keys=True).encode())
    return ({**mission_target_fields(target), "old": old, "new": mission, "changed": changed, "restart_bots": restart,
             "instruction_restart": affected,
             "request_id": request_id, "review": review}, {**intent, "review": review})


def preview_mission(package, fleet, mission, *, authority="operator", target=ENGINEER):
    return _review(package, fleet, mission, str(uuid4()), authority, target)[0]


def mission_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    # A receipt of another kind of edit (a team's projects) is not a mission operation.
    if kept is None or kept.get("kind") is not None:
        raise MissionReceiptMissing("The host has no mission operation with that identifier for this team.")
    return public_mission_outcome(kept)


_MISSION_REFUSALS = {
    "busy": "A host update is still pending. Inspect its status first.",
    "changed": "The team declaration changed. Preview it again.",
    "approval": "The approval changed. Preview the current mission again.",
}


def _mission_refusal(code, detail=None):
    return MissionError(detail if code == "conflict" else _MISSION_REFUSALS[code])


def recompose_mission(package, fleet, mission, request_id, review, *, target=ENGINEER,
                      authorize=lambda: "operator", guard=nullcontext):
    """Accept the reviewed source and authority under the updater's single writer lock."""
    def replay(existing):
        if (mission_target(existing) != target or existing["review"] != review or not isinstance(mission, str)
                or existing.get("mission_digest") != _digest(mission.encode())):
            raise MissionError("The operation identifier belongs to another preview.")
        return public_mission_outcome(existing)

    def reviewed(authority):
        preview, intent = _review(package, fleet, mission, request_id, authority, target)
        if preview["review"] != review:
            raise MissionError("The declaration or approval changed. Preview the current mission again.")
        if not preview["changed"]:
            raise MissionError("This mission is already set.")
        return intent

    return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                           guard=guard, owner_process=None, status=mission_status, refuse=_mission_refusal)


def _apply_reviewed(package, fleet, request_id, *, reviewed, replay, authorize, guard, owner_process, status, refuse):
    """Reserve and dispatch one reviewed one-team declaration edit under the updater's single writer lock.

    ``reviewed(authority)`` reviews the current inputs again and returns the frozen intent, or raises.
    ``replay(receipt)`` answers a receipt this request id already has, or raises. ``status`` is the
    kind's own receipt reader, and ``refuse(code, detail)`` its refusal. ``owner_process`` None means
    any authority but the operator's demands the enrolled owner process (a mission edit).
    """
    installation = package.installation
    _id(request_id)
    with UpdateStore(installation) as store:
        authority = authorize()
        existing = _receipt(installation, fleet, request_id)
        if existing is not None:
            return replay(existing)
        intent = reviewed(authority)
        current = store.load()
        if current is not None and (current["phase"] != "done" or current.get("health_errors")):
            raise refuse("busy")
        @contextmanager
        def reserve():
            # Recheck all declarations without rendering the roster twice under the writer lock.
            # check_candidate verifies the updater's actual render against the reviewed digests.
            snapshot, _, source = _review_inputs(package, fleet)
            if snapshot["fingerprint"] != intent["snapshot"] or _digest(source) != intent["source"]:
                raise refuse("changed")
            with guard():
                if authorize() == authority:
                    yield {"request_id": request_id, "mission_edit": intent}
                    return
            raise refuse("approval")
        try:
            record = _prepare_update_locked(store, target=package.source_revision, reserve_mission=reserve,
                                            mission_owner=(authority != "operator" if owner_process is None
                                                           else owner_process))
        except MissionConflict as exc:
            raise refuse("conflict", str(exc)) from exc
        _, dispatch = _dispatch_locked(store, record)
    return _dispatch_and_read(package, fleet, request_id, dispatch, status=status)


def _dispatch_and_read(package, fleet, request_id, dispatch, status=mission_status):
    if dispatch is not None:
        try:
            _run_dispatched(package.installation, dispatch, request_id)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # The native start can race its acknowledgement. Only the original
            # worker's durable entry proves that this request actually started.
            outcome = status(package, fleet, request_id)
            if outcome.get("dispatch") in {"entered", "finished"}:
                return outcome
            raise UpdateError("Native dispatch could not be confirmed. Inspect the original operation.") from exc
    return status(package, fleet, request_id)


def reviewed_declaration(package, record):
    """Return the original and approved bytes without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    updated = replace_mission(content, edit["mission"], mission_target(edit))
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the mission differs from its approved declaration")
    return path, content, updated


def reviewed_source(package, record):
    """The reviewed declaration's original bytes, still those its edit was reviewed against."""
    edit = record["mission_edit"]
    snapshot, path = _selected(package, edit["fleet"])
    if snapshot["fingerprint"] != edit["snapshot"] or record["before"] != record["target"]:
        raise MissionConflict("the reviewed configuration changed before recompose")
    try:
        if not stat.S_ISREG(_plain(path).lstat().st_mode):
            raise MissionError("The team declaration is unavailable.")
        content = path.read_bytes()
    except FileNotFoundError as exc:
        raise MissionConflict("the reviewed declaration disappeared before recompose") from exc
    if _digest(content) != edit["source"]:
        raise MissionConflict("the reviewed declaration changed before recompose")
    return path, content


def check_candidate(current, candidate, rendered, edit):
    """A one-field grant cannot publish other pending settings, tools or permissions."""
    from .config_install import change_effect
    from .config_plan import ConfigChange

    fleet = edit["fleet"]
    expected = dict(current["fleets"])
    original = expected[fleet]
    member = _member(mission_target(edit))
    proposed = _splice_mission(original["fleet"].encode(), edit["mission"], member)
    expected[fleet] = {**original, "fleet": proposed.decode()}
    if (current["fingerprint"] != edit["snapshot"] or expected != candidate["fleets"]
            or _digest(expected[fleet]["fleet"].encode()) != edit["proposed"]
            or current["units"] != candidate["units"]):
        raise MissionConflict("other team configuration changed; recompose refused")
    manifest = original["manifest"]
    if rendered.effects.get("authored_edit") != manifest:
        raise MissionConflict("reviewed declaration is missing from publication")
    changes = [change for change in rendered.changes if change.target != manifest]
    previous = {row["target"]: row["state"] for row in current["owned_outputs"]}
    # The builder proposes an ordinary directory only on its first creation.
    retained = {target for target, state in previous.items() if state["kind"] != "directory"}
    if retained != {change.target for change in changes if change.after["kind"] != "directory"}:
        raise MissionConflict("configuration output ownership changed; recompose refused")
    dirs = {name.removeprefix(fleet + "/"): Path(paths[0])
            for name, paths in rendered.effects["bot_paths"].items() if name.startswith(fleet + "/")}
    instructions = {str(path / "CLAUDE.md"): name for name, path in dirs.items()
                    if member is None or name == member}
    hashes = {}
    confs = {str(path / "bot.conf") for path in dirs.values()}
    stamps = {str(Path(path).parent / "runtime" / "composed.json")
              for path in rendered.effects["fleet_manifests"].values()}
    for change in changes:
        if change.after["kind"] == "directory" and change.target not in previous:
            raise MissionConflict("new runtime directories require a separate update")
        old = previous[change.target]
        # Compare the frozen destination to the last publication, including managed trees.
        if old["kind"] != "directory" and change_effect(ConfigChange(change.target, change.before, old)) != "unchanged":
            raise MissionConflict("published files have local changes; recompose refused")
        if change.target in instructions:
            hashes[instructions[change.target]] = change.after["sha256"]
            if change.after != {**old, "sha256": change.after["sha256"]}:
                raise MissionConflict("instruction file metadata changed; recompose refused")
        elif change.target in confs:
            line = b"export FLEET_MANIFEST_SHA256="
            data = rendered.content(change)
            reverted = data.replace(line + edit["proposed"].encode() + b"\n", line + edit["source"].encode() + b"\n")
            if {**change.after, "sha256": _digest(reverted)} != old:
                raise MissionConflict("other bot settings changed; recompose refused")
        elif change.target not in stamps and change.after != old:
            raise MissionConflict("other generated settings changed; recompose refused")
    if not hashes or _instruction_digest(hashes) != edit["instructions"]:
        raise MissionConflict("rendered instructions differ from the reviewed mission")
