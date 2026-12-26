"""Edit a team or member mission through the managed configuration updater."""
from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

import yaml

from . import mission_texts
from .active_config import read_current_config
from .config import load_fleet_snapshot
from .git_update import (
    ENGINEER, MissionConflict, UpdateError, UpdateStore, _canonical_request_id, _digest,
    _dispatch_locked, _plain, _prepare_update_locked, _ran_out, _run_dispatched, clear_unfinalized_addition,
    closing_update,
    mission_receipt as _receipt, mission_target, mission_target_fields, public_mission_outcome,
    valid_mission_target,
)
from .paths import Paths


class MissionError(ValueError):
    """A bounded explanation suitable for the CLI. ``code`` is the same in one fixed word, for a page:
    ``mission_text``, ``no_team``, ``no_bot``, ``team_file_edited``, ``already_set``, ``busy``, ``preview_lapsed``, and
    ``not_editable`` for everything that only the team file can change."""

    def __init__(self, message="", code="not_editable"):
        super().__init__(message)
        self.code = code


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
        raise MissionError("Select the team or an existing member from this team's roster.", "no_bot")
    return team.bots[member].mission or ""


def replace_mission(content, mission, target=ENGINEER):
    """Splice only the named scalar and prove the parsed result changed only that field."""
    return _splice_mission(content, mission, _member(target))


def _typed(mission):
    """A mission a person types: a goal's rule (``team_start._one_paragraph``), with spaces allowed at the
    ends. A text this computer already had is not held to it: it was accepted once."""
    from .plane.team_start import _one_paragraph

    if not isinstance(mission, str) or len(mission) > 2000 or not _one_paragraph(mission.strip(" ")):
        raise MissionError("Enter a single paragraph of up to 2000 printable characters.", "mission_text")
    return mission


#: What JSON writes as it is and YAML would refuse or read as a line break.
_ESCAPED = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")


def _quoted(mission):
    """One double-quoted YAML scalar on one line."""
    return _ESCAPED.sub(lambda char: f"\\u{ord(char[0]):04x}", json.dumps(mission, ensure_ascii=False))


def _splice_mission(content, mission, member):
    """An empty mission is written as an empty text, which reads as none."""
    if not isinstance(mission, str):
        raise MissionError("The mission must be a text field.")
    return splice_field(content, member, "mission", mission)


def splice_field(content, member, field, value):
    """One text field of the team, or of its bot ``member``, set in the file's own text and nothing else: the parsed
    result differs in that field alone. ``value`` None is written as ``null``, which reads as not set."""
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
        parent[field] = value
        scalar = _key(node, field)
        quoted = "null" if value is None else _quoted(value)
        if scalar is not None:
            if not isinstance(scalar, yaml.ScalarNode):
                raise MissionError(f"The {field} must be a text field.")
            start, end = scalar.start_mark.index, scalar.end_mark.index
            replacement = (" " if start == end and text[start - 1] == ":" else "") + quoted
            if text[start:end].endswith("\n"):
                replacement += "\r\n" if text[start:end].endswith("\r\n") else "\n"
        elif node.flow_style:
            start = end = node.value[0][0].start_mark.index if node.value else node.end_mark.index - 1
            replacement = f"{field}: " + quoted + (", " if node.value else "")
        else:
            start = end = node.value[0][0].start_mark.index
            newline = "\r\n" if "\r\n" in text else "\n"
            replacement = f"{field}: " + quoted + newline + " " * node.value[0][0].start_mark.column
        result = text[:start] + replacement + text[end:]
        if yaml.safe_load(result) == expected:
            return result.encode()
    except (yaml.YAMLError, KeyError, IndexError, TypeError, UnicodeError, RecursionError):
        pass
    raise MissionError(f"The {field} cannot be edited without changing another authored setting.")


def _selected(package, fleet):
    installation = package.installation
    if installation is None or not isinstance(fleet, str):
        raise MissionError("Select a launched team in its managed installation.")
    snapshot = read_current_config(installation.data_root, installation=installation, revision=package.source_revision)
    item = snapshot["fleets"].get(fleet)
    if item is None:
        raise MissionError("The selected team is not launched here.", "no_team")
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


def mission_history(package, fleet, target=None):
    """The current mission and the ones before it, newest first (``mission_texts.texts``).

    ``changed_in_file``: the current text is not the last one a kept change wrote, so somebody wrote it in
    the team file; when is not known."""
    current = read_mission(package, fleet, target)
    earlier = _earlier(package, fleet, current["target"])
    return {**current, "changed_in_file": bool(earlier) and earlier[0]["mission"] != current["mission"], "texts": earlier}


def _earlier(package, fleet, target):
    try:
        return mission_texts.texts(package.installation, fleet, target)
    except mission_texts.DamagedText as exc:
        raise MissionError(str(exc)) from exc


def _wanted(package, fleet, mission, earlier, target):
    """The text to set: the one a person typed, or the kept one ``earlier`` names."""
    if earlier is None:
        return _typed(mission)
    _member(target)
    for kept in _earlier(package, fleet, target):
        if kept["id"] == earlier:
            return kept["mission"]
    raise MissionError("This computer has no earlier mission with that identifier for this team or member.")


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
            raise MissionError("The host has unpublished edits. Review those edits before recomposing.",
                               "team_file_edited")
    return snapshot, path, content


def _renders_mission(proposed, mission, probe, name, paths):
    if probe is None:
        return mission in proposed
    from .composer import _own_words, compose_claude_md

    marker, team = probe
    marked = compose_claude_md(team.bots[name], team, paths)
    proposed = proposed.replace(_own_words(mission), mission)  # the probe has no signs, so it stands in no block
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


def _shown(mission):
    """A mission as instructions carry it: no space around it, and at most two blank lines in a row."""
    shown = mission.strip()
    while "\n\n\n\n" in shown:
        shown = shown.replace("\n\n\n\n", "\n\n\n")
    return shown


#: The recorded authority of a mission edit: the operator's own command.
_OPERATOR = "operator"


def takes_mission(new, member, mission):
    """Raises when the team as declared anew doesn't have this mission as its own."""
    if new.mission_file and not new.mission:
        raise MissionError("This team also has a longer mission file, which needs a mission. "
                           "Take mission_file out of the team file first.")
    if _mission(new, member) != mission:
        raise MissionError("This team's defaults give every member a mission. Change that in the team file first.")


def told_mission(path, updated, projects, new, member, mission, paths):
    """``{bot: instructions}`` of the bots that this mission is for, with ``new`` the team that ``updated`` declares.
    Raises when a custom template doesn't show the mission."""
    from .composer import compose_claude_md

    # A custom template can show the proposed words without reading this field.
    # Verify its substitution with a distinct in-memory value, never published.
    probe, shown = None, _shown(mission)
    if shown and (paths.overlay_templates / "claude.md.j2").is_file():
        # Same length, distinct first character, stable across case transformations, and an ordinary text.
        marker = "+" if shown.startswith("^") else "^"
        core = mission.strip()
        marked = mission.replace(core, "".join(char if char == "\n" else marker for char in core), 1)
        probe = (_shown(marked), _load(path, _splice_mission(updated, marked, member), projects))
    told = {}
    for name in sorted(new.bots) if member is None else [member]:
        told[name] = compose_claude_md(new.bots[name], new, paths)
        if not _renders_mission(told[name], shown, probe, name, paths):
            raise MissionError("The selected template does not render the proposed mission.")
    return told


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
    takes_mission(new, member, mission)
    root = package.installation.data_root
    paths = Paths(root, package=package, fleet_dir=None if path.parent == root else path.parent)
    published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
    changed = old != mission
    priors = {}
    for name in sorted(current_team.bots) if member is None else [member]:
        priors[name] = compose_claude_md(current_team.bots[name], current_team, paths)
        output = str(paths.bot_runtime(name) / "CLAUDE.md")
        if _digest(priors[name].encode()) != published.get(output, {}).get("sha256"):
            raise MissionError("The team has unpublished instruction changes. Review those before recomposing.",
                               "team_file_edited")
    told = told_mission(path, updated, item["projects"], new, member, mission, paths)
    hashes = {name: _digest(text.encode()) for name, text in told.items()}
    affected = [f"{fleet}/{name}" for name, text in told.items() if text != priors[name]]
    restart = sorted({f"{unit['fleet']}/{unit['bot']}" for unit in snapshot["units"]
                      if unit["scope"] == "bot" and unit["enroll"]}) if changed else []
    intent = {"target": target, "fleet": fleet, "snapshot": snapshot["fingerprint"], "mission": mission,
              "source": _digest(content), "proposed": _digest(updated),
              "instructions": _instruction_digest(hashes), "authority": authority}
    review = _review_of(request_id, intent)
    return ({**mission_target_fields(target), "old": old, "new": mission, "changed": changed, "restart_bots": restart,
             "instruction_restart": affected,
             "request_id": request_id, "review": review}, {**intent, "review": review})


def _review_of(request_id, intent):
    return _digest(json.dumps([request_id, intent], sort_keys=True).encode())


def seen_mission(package, fleet, mission, target):
    """Raises for a mission that a card can't show in full, or whose change could not be kept."""
    from .shown_text import has_hidden, something_to_see

    if has_hidden(_typed(mission)) or not something_to_see(mission):
        raise MissionError("Enter text that can be seen.", "mission_text")
    _earlier(package, fleet, target)  # a damaged text would stop the change itself, each time


def preview_unlabelled(package, fleet, mission, *, target):
    """``preview_mission`` for an approval whose label is known only once it is given (a card's names that card), and
    whose card must show all of the text. Returns the preview without its review, and ``review(authority)``, the review that same preview has under that
    label. Reads only."""
    seen_mission(package, fleet, mission, target)
    request_id = str(uuid4())
    preview, intent = _review(package, fleet, mission, request_id, None, target)
    if preview["old"].strip() == mission.strip():
        raise MissionError(_ALREADY_SET, "already_set")
    frozen = {key: value for key, value in intent.items() if key != "review"}

    def review(authority):
        return _review_of(request_id, {**frozen, "authority": authority})

    return {key: value for key, value in preview.items() if key != "review"}, review


_ALREADY_SET = "This mission is already set."


def preview_mission(package, fleet, mission=None, *, earlier=None, target=ENGINEER):
    mission = _wanted(package, fleet, mission, earlier, target)
    return _review(package, fleet, mission, str(uuid4()), _OPERATOR, target)[0]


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
    return MissionError(detail if code == "conflict" else _MISSION_REFUSALS[code],
                        "busy" if code == "busy" else "preview_lapsed")


def recompose_mission(package, fleet, mission, request_id, review, *, earlier=None, target=ENGINEER,
                      authorize=lambda: _OPERATOR, guard=nullcontext, by=_OPERATOR):
    """Accept the reviewed source under the updater's single writer lock.

    ``authorize()`` returns the label of the approval, the same at both calls under that lock, or raises; ``guard``
    is what else must hold there, just before the change is reserved; ``by`` is who the history names."""
    mission, replaced = _wanted(package, fleet, mission, earlier, target), None

    def replay(existing):
        if (mission_target(existing) != target or existing["review"] != review
                or existing.get("mission_digest") != _digest(mission.encode())):
            raise MissionError("The operation identifier belongs to another preview.")
        return public_mission_outcome(existing)

    def reviewed(authority):
        nonlocal replaced
        preview, intent = _review(package, fleet, mission, request_id, authority, target)
        if preview["review"] != review:
            raise MissionError("The declaration or approval changed. Preview the current mission again.",
                               "preview_lapsed")
        if not preview["changed"]:
            raise MissionError(_ALREADY_SET, "already_set")
        replaced = preview["old"]
        return intent

    @contextmanager
    def keeping():
        keep_mission(package, request_id, fleet=fleet, target=target, before=replaced, after=mission, by=by)
        with guard():
            yield

    return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                           guard=keeping, status=mission_status, refuse=_mission_refusal)


def keep_mission(package, request_id, **kept):
    """Keep both texts of a change that is about to be reserved (``mission_texts.keep``), or raise."""
    try:
        mission_texts.keep(package.installation, request_id, **kept)
    except mission_texts.DamagedText as exc:
        raise MissionError(f"{exc} Nothing was changed.") from exc
    except (OSError, ValueError) as exc:
        raise MissionError("The current mission could not be kept, so nothing was changed.") from exc


def _apply_reviewed(package, fleet, request_id, *, reviewed, replay, authorize, guard, status, refuse):
    """Reserve and dispatch one reviewed one-team declaration edit under the updater's single writer lock.

    ``reviewed(authority)`` reviews the current inputs again and returns the frozen intent, or raises.
    ``replay(receipt)`` answers a receipt this request id already has, or raises. ``status`` is the
    kind's own receipt reader, and ``refuse(code, detail)`` its refusal.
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
        if closing_update(store, current) is not None or _ran_out(current):
            # One that stopped nobody and was cut off before it was closed.
            try:
                current = clear_unfinalized_addition(store)
            except UpdateError as exc:
                raise refuse("conflict", str(exc)) from exc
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
            record = _prepare_update_locked(store, target=package.source_revision, reserve_mission=reserve)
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
            if outcome.get("dispatch") in {"entered", "finished"} or outcome["phase"] == "refused":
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
