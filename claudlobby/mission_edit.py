"""Edit the engineer's authored mission through the managed configuration updater."""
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
from .git_update import (MissionConflict, UpdateError, UpdateStore, _canonical_request_id, _digest, _dispatch_locked, _plain, _prepare_update_locked,
                         _run_dispatched, mission_receipt as _receipt, public_mission_outcome)
from .paths import Paths


class MissionError(ValueError):
    """A bounded explanation suitable for the CLI and an admitted owner."""


class MissionReceiptMissing(MissionError):
    """The supplied operation has no receipt for this fleet."""


def _key(node, name):
    if not isinstance(node, yaml.MappingNode):
        raise MissionError("The engineer needs its own mapping in the team declaration.")
    matches = [value for key, value in node.value if key.value == name]
    if len(matches) > 1:
        raise MissionError("The team declaration contains a duplicate setting.")
    return next(iter(matches), None)


def replace_mission(content, mission):
    """Splice only the named scalar and prove the parsed result changed only that field."""
    if (not isinstance(mission, str) or not mission.strip() or len(mission) > 2000
            or not mission.isprintable() or len(mission.splitlines()) != 1):
        raise MissionError("Enter a single paragraph of up to 2000 printable characters.")
    try:
        text = content.decode()
        tree = yaml.compose(text, Loader=yaml.SafeLoader)
        node = _key(_key(_key(tree, "fleet"), "bots"), "engineer")
        scalar = _key(node, "mission")
        quoted = json.dumps(mission, ensure_ascii=False)
        if scalar is not None:
            if not isinstance(scalar, yaml.ScalarNode):
                raise MissionError("The mission must be a text field.")
            start, end = scalar.start_mark.index, scalar.end_mark.index
            replacement = quoted
            if text[start:end].endswith("\n"):
                replacement += "\r\n" if text[start:end].endswith("\r\n") else "\n"
        elif node.flow_style:
            start = end = node.start_mark.index + 1
            replacement = "mission: " + quoted + (", " if node.value else "")
        else:
            start = end = node.value[0][0].start_mark.index
            newline = "\r\n" if "\r\n" in text else "\n"
            replacement = "mission: " + quoted + newline + " " * node.value[0][0].start_mark.column
        result = text[:start] + replacement + text[end:]
        old = yaml.safe_load(text)
        fleet = old["fleet"]
        bots = fleet["bots"]
        expected = {**old, "fleet": {**fleet, "bots": {**bots, "engineer": {**bots["engineer"], "mission": mission}}}}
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
    if "engineer" not in fleet.bots:
        raise MissionError("The team has no engineer.")
    return fleet


def _authored(path):
    if _plain(path).is_file():
        return path.read_bytes()
    raise MissionError("The team declaration is unavailable.")


def read_mission(package, fleet):
    snapshot, path = _selected(package, fleet)
    team = _load(path, _authored(path), snapshot["fleets"][fleet]["projects"])
    if team.name != fleet:
        raise MissionError("The selected team declaration changed.")
    return {"mission": team.bots["engineer"].mission or ""}


def _id(value):
    if _canonical_request_id(value):
        return value
    raise MissionError("Select the original operation.")


def _review(package, fleet, mission, request_id, authority):
    from .composer import compose_claude_md
    snapshot, path = _selected(package, fleet)
    item = snapshot["fleets"][fleet]
    content = _authored(path)
    for name, member in snapshot["fleets"].items():
        source = _plain(Path(member["manifest"]))
        declared = content if name == fleet else _authored(source)
        projects = _plain(source.with_name("projects.yaml"))
        present = projects.read_bytes() if projects.exists() else None
        if declared != member["fleet"].encode() or present != (
                member["projects"].encode() if member["projects"] is not None else None):
            raise MissionError("The host has unpublished edits. Review those edits before recomposing.")
    current_team = _load(path, content, item["projects"])
    old = current_team.bots["engineer"].mission or ""
    updated = replace_mission(content, mission)
    new = _load(path, updated, item["projects"])
    root = package.installation.data_root
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    instructions_path = str(paths.bot_runtime("engineer") / "CLAUDE.md")
    published = next((row["state"] for row in snapshot["owned_outputs"] if row["target"] == instructions_path), {})
    previous = compose_claude_md(current_team.bots["engineer"], current_team, paths)
    if _digest(previous.encode()) != published.get("sha256"):
        raise MissionError("The engineer has unpublished instruction changes. Review those before recomposing.")
    instructions = compose_claude_md(new.bots["engineer"], new, paths)
    if new.name != fleet or mission not in instructions:
        raise MissionError("The selected template does not render the proposed mission.")
    changed = old != mission
    restart = sorted({f"{unit['fleet']}/{unit['bot']}" for unit in snapshot["units"]
                      if unit["scope"] == "bot" and unit["enroll"]}) if changed else []
    intent = {"fleet": fleet, "snapshot": snapshot["fingerprint"], "mission": mission,
              "source": _digest(content), "proposed": _digest(updated),
              "instructions": _digest(instructions.encode()), "authority": authority}
    review = _digest(json.dumps([request_id, intent], sort_keys=True).encode())
    return ({"old": old, "new": mission, "changed": changed, "restart_bots": restart,
             "instruction_restart": [f"{fleet}/engineer"] if changed else [],
             "request_id": request_id, "review": review}, {**intent, "review": review})


def preview_mission(package, fleet, mission, *, authority="operator"):
    return _review(package, fleet, mission, str(uuid4()), authority)[0]


def mission_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None:
        raise MissionReceiptMissing("The host has no mission operation with that identifier for this team.")
    return public_mission_outcome(kept)


def recompose_mission(package, fleet, mission, request_id, review, *, authorize=lambda: "operator", guard=nullcontext):
    """Accept the reviewed source and authority under the updater's single writer lock."""
    installation = package.installation
    _id(request_id)
    with UpdateStore(installation) as store:
        authority = authorize()
        existing = _receipt(installation, fleet, request_id)
        if existing is not None:
            if (existing["review"] != review or not isinstance(mission, str)
                    or existing.get("mission_digest") != _digest(mission.encode())):
                raise MissionError("The operation identifier belongs to another preview.")
            return public_mission_outcome(existing)
        preview, intent = _review(package, fleet, mission, request_id, authority)
        if preview["review"] != review:
            raise MissionError("The declaration or approval changed. Preview the current mission again.")
        if not preview["changed"]:
            raise MissionError("The engineer already has this mission.")
        current = store.load()
        if current is not None and (current["phase"] != "done" or current.get("health_errors")):
            raise MissionError("A host update is still pending. Inspect its status first.")
        @contextmanager
        def reserve():
            if _review(package, fleet, mission, request_id, authority)[0]["review"] != review:
                raise MissionError("The team declaration changed. Preview it again.")
            with guard():
                if authorize() == authority:
                    yield {"request_id": request_id, "mission_edit": intent}
                    return
            raise MissionError("The approval changed. Preview the current mission again.")
        try:
            record = _prepare_update_locked(store, target=package.source_revision, reserve_mission=reserve,
                                            mission_owner=authority != "operator")
        except MissionConflict as exc:
            raise MissionError(str(exc)) from exc
        _, dispatch = _dispatch_locked(store, record)
    return _dispatch_and_read(package, fleet, request_id, dispatch)


def _dispatch_and_read(package, fleet, request_id, dispatch):
    if dispatch is not None:
        try:
            _run_dispatched(package.installation, dispatch, request_id)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # The native start can race its acknowledgement. Only the original
            # worker's durable entry proves that this request actually started.
            outcome = mission_status(package, fleet, request_id)
            if outcome.get("dispatch") in {"entered", "finished"}:
                return outcome
            raise UpdateError("Native dispatch could not be confirmed. Inspect the original operation.") from exc
    return mission_status(package, fleet, request_id)


def reviewed_declaration(package, record):
    """Return the original and approved bytes without writing the declaration."""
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
    updated = replace_mission(content, edit["mission"])
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the mission differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit):
    """A one-field grant cannot publish other pending settings, tools or permissions."""
    fleet = edit["fleet"]
    expected = dict(current["fleets"])
    original = expected[fleet]
    expected[fleet] = {**original, "fleet": replace_mission(original["fleet"].encode(), edit["mission"]).decode()}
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
    sources = rendered.effects["bot_paths"]
    instructions = str(Path(sources[f"{fleet}/engineer"][0]) / "CLAUDE.md")
    confs = {str(Path(paths[0]) / "bot.conf") for name, paths in sources.items()
             if name.startswith(fleet + "/")}
    stamps = {str(Path(path).parent / "runtime" / "composed.json")
              for path in rendered.effects["fleet_manifests"].values()}
    for change in changes:
        if change.after["kind"] == "directory" and change.target not in previous:
            raise MissionConflict("new runtime directories require a separate update")
        old = previous[change.target]
        if change.target == instructions:
            if change.after != {**old, "sha256": edit["instructions"]}:
                raise MissionConflict("rendered engineer instructions differ from the reviewed mission")
        elif change.target in confs:
            line = b"export FLEET_MANIFEST_SHA256="
            data = rendered.content(change)
            reverted = data.replace(line + edit["proposed"].encode() + b"\n", line + edit["source"].encode() + b"\n")
            if {**change.after, "sha256": _digest(reverted)} != old:
                raise MissionConflict("other bot settings changed; recompose refused")
        elif change.target not in stamps and change.after != old:
            raise MissionConflict("other generated settings changed; recompose refused")
