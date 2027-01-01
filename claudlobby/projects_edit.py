"""Add or remove one of a team's git projects through the managed configuration updater.

One reviewed change per operation: add one project on this computer to the team's
``fleet.defaults.projects``, or remove one. The change rides the mission edit's slot in the
update record (``mission_edit`` with ``kind: projects``), so it has the same receipts, status,
archive and refusal of a render nobody consented to. Nothing here clones, moves or deletes a
copy: each bot clones a missing copy when it starts, and a removed project's copies stay where
they are. The caller's approval is the only authority (``apply_projects``).

Refusals carry one fixed ``code`` (``ProjectsRefused``): ``no_team``, ``team_file_edited``,
``busy``, ``bot_projects``, ``not_a_project_team``, ``not_a_project``, ``already_added``,
``name_taken``, ``too_many_projects``, ``not_added``, ``github_project``, ``project_has_bar``,
``last_project`` and ``preview_lapsed``.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import re
from uuid import uuid4

import yaml

from .config import PROJECT_NAME_RE, _parse_projects
from .git_update import (
    MissionConflict, UpdateBusyError, UpdateError, UpdateStore, _digest, _ran_out, closing_update,
    mission_receipt as _receipt, public_mission_outcome, read_update, valid_projects_change,
)
from .mission_edit import (
    MissionError, MissionReceiptMissing, _apply_reviewed, _id, _key, _load, _review_inputs, _selected,
    reviewed_source,
)
from .paths import Paths

#: Projects one team may keep.
TEAM_LIMIT = 20
#: The files of each team bot a projects change may change, beside the fleets' composed.json stamps.
TEAM_FILES = ("bot.conf", "CLAUDE.md", ".claude/settings.local.json")


class ProjectsRefused(MissionError):
    """A refusal the caller can name: ``code`` is one fixed word (see the module docstring)."""

    def __init__(self, code, cause=None):
        super().__init__(code, code, cause)


def _last_end(node):
    """Where a node's last scalar ends (an empty collection's own end)."""
    while isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and node.value:
        node = node.value[-1][1] if isinstance(node, yaml.MappingNode) else node.value[-1]
    return node.end_mark.index


def _line_after(text, index):
    """The start of the line after ``index``. A block scalar already ends there."""
    if index and text[index - 1] == "\n":
        return index
    newline = text.find("\n", index)
    return len(text) if newline < 0 else newline + 1


def _sequence(text):
    """The ``fleet.defaults.projects`` block sequence, after the shape refusals."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    fleet = _key(root, "fleet")
    bots = _key(fleet, "bots")
    if isinstance(bots, yaml.MappingNode):
        for _, bot in bots.value:
            if isinstance(bot, yaml.MappingNode) and _key(bot, "projects") is not None:
                raise ProjectsRefused("bot_projects")
    defaults = _key(fleet, "defaults")
    projects = _key(defaults, "projects") if defaults is not None else None
    if (projects is None or isinstance(projects, yaml.SequenceNode) and not projects.value
            or isinstance(projects, yaml.ScalarNode) and projects.tag == "tag:yaml.org,2002:null"):
        raise ProjectsRefused("not_a_project_team")
    if (not isinstance(projects, yaml.SequenceNode) or projects.flow_style
            or not all(isinstance(item, yaml.MappingNode) for item in projects.value)):
        raise ProjectsRefused("team_file_edited")
    # An anchor or alias on the list or in it would carry the splice somewhere else.
    start, end = projects.start_mark.index, projects.end_mark.index
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if ((isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None)
                and start <= event.start_mark.index < end):
            raise ProjectsRefused("team_file_edited")
    for item in projects.value:
        _key(item, "name")
    return projects


def splice_projects(content, change):
    """Add or remove one item of ``fleet.defaults.projects``, and prove the parsed result changed only that.

    An added item is one JSON flow line at the dash column, after the last item's last scalar.
    A removed item loses its lines from its dash to the line after its last scalar, so a
    following comment or key stays. Anything else refuses ``team_file_edited``.
    """
    try:
        text = content.decode()
        sequence = _sequence(text)
        expected = yaml.safe_load(text)
        parent = expected
        for key in ("fleet", "defaults"):
            parent[key] = dict(parent[key])
            parent = parent[key]
        listed = list(parent["projects"])
        names = [entry.get("name") for entry in listed]
        if change["op"] == "add":
            item = {"name": change["name"], "origin": dict(change["origin"]), "merge": "ask"}
            newline = "\r\n" if "\r\n" in text else "\n"
            at = _line_after(text, _last_end(sequence.value[-1]))
            line = " " * sequence.start_mark.column + "- " + json.dumps(item, ensure_ascii=False) + newline
            if at == len(text) and not text.endswith("\n"):
                line = newline + line
            result = text[:at] + line + text[at:]
            parent["projects"] = [*listed, item]
        else:
            index = names.index(change["name"])
            node = sequence.value[index]
            dash = node.start_mark.index - 1
            while dash >= 0 and text[dash] == " ":
                dash -= 1
            start = text.rfind("\n", 0, max(dash, 0)) + 1
            if dash < 0 or text[dash] != "-" or text[start:dash].strip(" "):
                raise ProjectsRefused("team_file_edited")
            result = text[:start] + text[_line_after(text, _last_end(node)):]
            parent["projects"] = listed[:index] + listed[index + 1:]
        if yaml.safe_load(result) == expected:
            return result.encode()
    except ProjectsRefused:
        raise
    except (MissionError, yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError, ValueError,
            UnicodeError, RecursionError):
        pass
    raise ProjectsRefused("team_file_edited")


def _listed(team):
    """The team's one projects list: every bot keeps the fleet default."""
    lists = {tuple(bot.projects) for bot in team.bots.values()}
    if len(lists) != 1:
        raise ProjectsRefused("team_file_edited")
    return next(iter(lists))


def _change(op, name, origin, listed, team):
    if op not in {"add", "remove"} or not isinstance(name, str) or not PROJECT_NAME_RE.fullmatch(name):
        raise MissionError("Select one project change.")
    kept = {project.name: project for project in listed}
    if op == "add":
        try:
            (project,) = _parse_projects([{"name": name, "origin": origin, "merge": "ask"}], "project")
        except (ValueError, TypeError) as exc:
            raise ProjectsRefused("not_a_project") from exc
        if project.local is None or project.origin != origin:
            raise ProjectsRefused("not_a_project")
        if name in kept:
            raise ProjectsRefused("already_added" if kept[name].origin == project.origin else "name_taken")
        if len(kept) >= TEAM_LIMIT:
            raise ProjectsRefused("too_many_projects")
        return {"op": "add", "name": name, "origin": project.origin}
    if origin is not None:
        raise MissionError("A removal names its project only.")
    if name not in kept:
        raise ProjectsRefused("not_added")
    if kept[name].github is not None:
        raise ProjectsRefused("github_project")
    entry = team.projects.get(name)
    if entry is not None and entry.declared and not team.projects_derived:
        # Its own done bar in projects.yaml would be left with no repository.
        raise ProjectsRefused("project_has_bar")
    if len(kept) == 1:
        # A team keeps at least one, so no bot gains or loses a whole output.
        raise ProjectsRefused("last_project")
    return {"op": "remove", "name": name, "origin": kept[name].origin}


def _proven(path, updated, projects_yaml, listed, change):
    """The spliced team: every bot keeps exactly the new list, and the registry holds each project."""
    try:
        team = _load(path, updated, projects_yaml)
    except (MissionError, ValueError, yaml.YAMLError) as exc:
        raise ProjectsRefused("team_file_edited") from exc
    names = [project.name for project in listed]
    names = [*names, change["name"]] if change["op"] == "add" else [name for name in names if name != change["name"]]
    for bot in team.bots.values():
        if ([project.name for project in bot.projects] != names
                or change["op"] == "add" and bot.projects[-1].origin != change["origin"]):
            raise ProjectsRefused("team_file_edited")
    declared = {repo for entry in team.projects.values() if entry.declared for repo in entry.repos}
    for project in _listed(team):
        # A GitHub project may be held by the declared entry that lists its repository.
        if project.name not in team.projects and not (project.github and project.github in declared):
            raise ProjectsRefused("team_file_edited")
    return team


def _render(package, snapshot, path, content, updated=None):
    """Every committed team rendered in memory, as the updater renders a reviewed edit, but with the
    declaration at ``path`` as ``updated``, or kept as ``content``. No output is written."""
    from .config_plan import ConfigPlanBuilder
    from .config_staging import _render_configuration

    root = package.installation.data_root
    fleet_paths = [Paths(root, package=package, fleet_dir=None if Path(item["manifest"]).parent == root
                         else Path(item["manifest"]).parent) for item in snapshot["fleets"].values()]
    return _render_configuration(fleet_paths, ConfigPlanBuilder(root, effects={}), root=root, package=package,
                                 log=lambda _message: None, validation_warning=None,
                                 declaration_edit=(path, content, content if updated is None else updated))


def _team_files(effects, fleet, names=TEAM_FILES):
    return {str(Path(paths[0]) / name) for bot, paths in effects["bot_paths"].items()
            if bot.startswith(fleet + "/") for name in names}


def _content(state):
    """What a published file holds, or each file of a published folder; None for anything else."""
    if state.get("kind") == "tree":
        return {name: file["sha256"] for name, file in state["files"].items()}
    return state.get("sha256")


def _as_published(builder, published, targets):
    """Whether each target renders, from the current inputs, to exactly its last publication, or is in neither."""
    for target in targets:
        change, state = builder.changes.get(target), published.get(target) or {}
        content = _content(change.after) if change is not None else None
        if content != _content(state) or content is None and not (
                change is not None and change.after["kind"] == state.get("kind") == "absent"):
            return False
    return True


def _but_content(state):
    """A published file's state without what it holds. In a folder of skills only a ``SKILL.md`` may hold something new:
    the other files, and each one's mode, are part of its state."""
    if state.get("kind") == "tree":
        return {**state, "files": {name: {**file, "sha256": None} if Path(name).name == "SKILL.md" else file
                                   for name, file in state["files"].items()}}
    return {**state, "sha256": None}


def _review(package, fleet, op, name, origin, request_id, authority):
    from . import claudron_compat
    from .validator import validate

    try:
        _, path = _selected(package, fleet)
    except (MissionError, UpdateError) as exc:
        # Not launched here, or its declaration's path is redirected.
        raise ProjectsRefused("no_team") from exc
    root = package.installation.data_root
    if not path.is_relative_to(root / "local"):
        raise ProjectsRefused("no_team")
    try:
        snapshot, path, content = _review_inputs(package, fleet)
        item = snapshot["fleets"][fleet]
        team = _load(path, content, item["projects"])
        if team.name != fleet:
            raise MissionError("The selected team declaration changed.")
        # The team's published files must still be what its current declaration renders, so the
        # splice alone explains what the update changes in them.
        builder = _render(package, snapshot, path, content)
        published = {row["target"]: row["state"] for row in snapshot["owned_outputs"]}
        current = _as_published(builder, published, _team_files(builder.effects, fleet))
        text = content.decode()
    except (MissionError, ValueError, OSError, yaml.YAMLError) as exc:
        raise ProjectsRefused("team_file_edited") from exc
    if not current:
        raise ProjectsRefused("team_file_edited")
    try:
        record = read_update(package.installation)
    except UpdateError as exc:
        raise ProjectsRefused("busy") from exc
    # One that stopped nobody and is only not closed yet is no reason: ``_apply_reviewed`` closes it first.
    if (record is not None and (record["phase"] != "done" or record.get("health_errors"))
            and closing_update(UpdateStore(package.installation), record) is None and not _ran_out(record)):
        raise ProjectsRefused("busy")
    try:
        _sequence(text)
    except ProjectsRefused:
        raise
    except (MissionError, yaml.YAMLError, RecursionError) as exc:
        raise ProjectsRefused("team_file_edited") from exc
    listed = _listed(team)
    change = _change(op, name, origin, listed, team)
    updated = splice_projects(content, change)
    new = _proven(path, updated, item["projects"], listed, change)
    try:
        report = validate(new, Paths(root, package=package, fleet_dir=path.parent),
                          migration_reader=claudron_compat.vault_migration_reader())
    except (ValueError, OSError) as exc:
        raise ProjectsRefused("team_file_edited") from exc
    if report.has_errors:
        # A render refusal must never land after the approval.
        raise ProjectsRefused("team_file_edited")
    # Activation stops every enrolled bot on the computer and starts it again: this team's first.
    restart = sorted({f"{unit['fleet']}/{unit['bot']}" for unit in snapshot["units"]
                      if unit["scope"] == "bot" and unit["enroll"]},
                     key=lambda unit: (not unit.startswith(fleet + "/"), unit))
    intent = {"kind": "projects", "fleet": fleet, "snapshot": snapshot["fingerprint"], "source": _digest(content),
              "proposed": _digest(updated), "change": change, "authority": authority}
    review = _review_of(request_id, intent)
    preview = {"fleet": fleet, "change": change, "projects": sorted(project.name for project in _listed(new)),
               "restart": restart, "other_teams": any(not unit.startswith(fleet + "/") for unit in restart),
               "request_id": request_id, "review": review}
    return preview, {**intent, "review": review}


def _review_of(request_id, intent):
    return _digest(json.dumps([request_id, intent], sort_keys=True).encode())


def preview_projects(package, fleet, op, name, *, origin=None, authority):
    """Review one change with reads only: ``op`` is ``add`` (with ``origin={"local": PATH}``) or ``remove``.

    Returns ``{fleet, change, projects, restart, other_teams, request_id, review}``: the team's
    project names after the change, every enrolled bot the update restarts (this team first) and a
    review that binds the snapshot, the declaration before and after, the change and ``authority``.
    """
    return _review(package, fleet, op, name, origin, str(uuid4()), authority)[0]


def preview_unlabelled(package, fleet, op, name, *, origin=None):
    """``preview_projects`` for an approval whose label is known only once it is given (the computer
    run's card label names the approved card). Returns the preview without its review, and
    ``review(authority)``, the review that same preview has under that label. Reads only."""
    request_id = str(uuid4())
    preview, intent = _review(package, fleet, op, name, origin, request_id, None)
    frozen = {key: value for key, value in intent.items() if key != "review"}

    def review(authority):
        return _review_of(request_id, {**frozen, "authority": authority})

    return {key: value for key, value in preview.items() if key != "review"}, review


def projects_status(package, fleet, request_id):
    kept = _receipt(package.installation, fleet, _id(request_id))
    if kept is None or kept.get("kind") != "projects":
        raise MissionReceiptMissing("The host has no projects operation with that identifier for this team.")
    return public_mission_outcome(kept)


_REFUSALS = {"busy": "busy", "changed": "preview_lapsed", "approval": "preview_lapsed", "conflict": "preview_lapsed"}


def apply_projects(package, fleet, change, request_id, review, *, authorize, guard=nullcontext):
    """Dispatch one reviewed change, and return its receipt.

    The caller's approval is the only authority: ``authorize()`` returns its label, the same at both
    calls under the update lock, or raises. No grant is read or written. The update's authorize
    stage is the operator gate, as for a team start or an answer: that gate is the boundary. A
    request id that already has a receipt is refused, never replayed.
    """
    if not valid_projects_change(change):
        raise MissionError("Select one reviewed project change.")

    def reviewed(authority):
        preview, intent = _review(package, fleet, change["op"], change["name"],
                                  change["origin"] if change["op"] == "add" else None, request_id, authority)
        if preview["review"] != review or intent["change"] != change:
            raise ProjectsRefused("preview_lapsed")
        return intent

    def replay(_existing):
        raise ProjectsRefused("preview_lapsed")

    try:
        return _apply_reviewed(package, fleet, request_id, reviewed=reviewed, replay=replay, authorize=authorize,
                               guard=guard, status=projects_status,
                               refuse=lambda code, _detail=None: ProjectsRefused(_REFUSALS[code], code))
    except UpdateBusyError as exc:
        raise ProjectsRefused("busy") from exc


def reviewed_declaration(package, record):
    """The original and approved bytes, without writing the declaration."""
    edit = record["mission_edit"]
    path, content = reviewed_source(package, record)
    try:
        updated = splice_projects(content, edit["change"])
    except MissionError as exc:
        raise MissionConflict("the projects change no longer applies to its declaration") from exc
    if _digest(updated) != edit["proposed"]:
        raise MissionConflict("the projects change differs from its approved declaration")
    return path, content, updated


def check_candidate(current, candidate, rendered, edit, *, package, candidate_source=None):
    """A reviewed projects change publishes the splice and nothing else; anything more is a conflict."""
    prove_candidate(current, candidate, rendered, edit, package=package, candidate_source=candidate_source,
                    splice=lambda content: splice_projects(content, edit["change"]), names=TEAM_FILES)


def prove_candidate(current, candidate, rendered, edit, *, package, candidate_source, splice, names, stays=None,
                    joins=None, begins=(), trades=(), leaves=None, ends=(), proves=None):
    """The candidate publishes ``splice`` of the team's declaration and nothing else; anything more is a conflict.

    Only ``names`` of the team's bots and the teams' stamps may differ from what is published: what a bot may do
    (its settings and hooks, its tools) is not among them unless ``names`` says so. ``stays(name, content)`` gives the
    part of one of those files that must be the same before and after; a file in a folder of skills goes by its name
    there. ``joins`` is the one bot that the splice adds to the team: then its own service and what is made in its own
    folder, where nothing is yet, may be there too, the computer's list of bots' names may gain it, and the bots after
    it in the computer's start order may wait longer before they start (``_starts_later``). ``begins`` are the team's timed
    jobs that may start or change with that bot; then a file or a skill in ``names`` that wasn't there may come too.
    ``trades`` are the two bots of which one runs the team in the other's place: their skills and who they sign as may
    change with that, and so may the computer's start order.
    ``leaves`` is the one bot that the splice takes off the team, and ``ends`` are the team's timed jobs that go with it:
    then its service and what was made in its own folder have to be gone from the candidate, the computer's list of bots'
    names loses it, and the bots after it in the start order may wait less.
    ``proves(prior, spliced)`` gets this stage's two renders last, and raises for what else must hold.
    ``candidate_source`` is the checkout the candidate was rendered from (the record's), when it is not this
    stage's own.
    """
    try:
        _check(current, candidate, rendered, edit, package, candidate_source, splice, names, stays, joins, begins, trades,
               leaves, ends, proves)
    except MissionConflict:
        raise
    except (MissionError, ValueError, KeyError, TypeError, OSError, yaml.YAMLError, RecursionError) as exc:
        raise MissionConflict("the reviewed change cannot be proven; recompose refused") from exc


def _as_git_keeps(node):
    """A package input's state as Git keeps it: kinds, names, contents, link targets and each file's
    executable bit. The rest of a mode is the umask of whoever made the checkout: the installed one
    the installer's, a candidate worktree the updater caller's. Git never sets the setuid, setgid or
    sticky bits, so any of those still counts as a change. Absent paths and unfollowed links carry no
    mode and compare whole."""
    if node["kind"] == "file":
        return {"kind": "file", "executable": bool(node["mode"] & 0o100), "special": node["mode"] & 0o7000,
                "sha256": node["sha256"]}
    if node["kind"] == "directory":
        return {"kind": "directory", "special": node["mode"] & 0o7000,
                "entries": {name: _as_git_keeps(child) for name, child in node["entries"].items()}}
    if node["kind"] == "symlink" and "content" in node:
        return {**node, "content": _as_git_keeps(node["content"])}
    return node


def _same_inputs(prior, rendered, source, candidate):
    """Whether the candidate read exactly the inputs this stage's render read, in the same state.

    The one expected difference: this stage reads the package's own files (its library, templates
    and scripts) from its own checkout ``source``, and the candidate may read them from its
    ``candidate`` checkout of the same revision. Such a file is matched by its place in the
    checkout and its state as Git keeps it (``_as_git_keeps``): the two checkouts were made under
    different umasks. No other input may be missing or extra.
    """
    from .config_plan import same_input
    moved = source is not None and candidate is not None and candidate != source
    matched = set()
    for key, state in prior.inputs.items():
        if same_input(rendered.inputs.get(key), state):
            matched.add(key)
            continue
        path = Path(key)
        if not moved or not path.is_relative_to(source):
            return False
        theirs_key = str(candidate / path.relative_to(source))
        theirs = rendered.inputs.get(theirs_key)
        if (theirs is None or theirs["follow_links"] != state["follow_links"]
                or not same_input(_as_git_keeps(theirs["state"]["node"]), _as_git_keeps(state["state"]["node"]))):
            return False
        matched.add(theirs_key)
    return matched == set(rendered.inputs)


def _same_shared_inputs(one, other):
    """Whether every input that both of this stage's renders read was in the same state. A new voice is read by one of
    them only."""
    from .config_plan import same_input
    return all(same_input(one[key], other[key]) for key in one.keys() & other.keys())


def _stamp(data, moved=None):
    """A composed.json stamp without its compose time. ``moved`` is ``(candidate, source)``: a package file the
    candidate read from its own checkout (its system.yaml) is named by its place in this stage's checkout, as in
    ``_same_inputs``."""
    stamp = json.loads(data)
    stamp.pop("composed_at")
    if moved is not None:
        for entry in stamp["files"].values():
            path = Path(entry["path"])
            if path.is_relative_to(moved[0]):
                entry["path"] = str(moved[1] / path.relative_to(moved[0]))
    return stamp


def _staying(builder, target, stays):
    """What ``stays`` keeps of one of the team's files, or of each file in its folder of skills."""
    state = builder.changes[target].after
    files = state["files"] if state["kind"] == "tree" else {Path(target).name: state}
    return {name: stays(name, builder.contents[file["sha256"]]) for name, file in files.items()}


#: How long a bot's service waits before it starts, so that not all of them start at once (``composer.bot_boot_delay_s``).
_WAITS = re.compile(rb"^ExecStartPre=/bin/sleep [0-9]+\n", re.MULTILINE)


def _starts_later(target, old, prior, spliced):
    """Whether this published file is a service that one bot more or less on the computer, or another lead, gives another
    place in the start order, and nothing else."""
    before, after = prior.changes.get(target), spliced.changes.get(target)
    if not target.endswith(".service") or before is None or after is None or before.after != old:
        return False
    was, now = (render.contents[change.after["sha256"]] for render, change in ((prior, before), (spliced, after)))
    return _but_content(after.after) == _but_content(old) and _WAITS.sub(b"", was) == _WAITS.sub(b"", now)


def _other_units(units, fleet, one, jobs, trades):
    """The services but those of the ``one`` bot that joins or leaves and of the ``jobs`` that begin or end with it. With
    such a bot, or with two that change places, the content of the others is left to each file."""
    if one is None and not trades:
        return units
    return [{key: value for key, value in unit.items() if key != "sha256"} for unit in units
            if (unit["scope"], unit["fleet"], unit["bot"]) != ("bot", fleet, one)
            and not ((unit["scope"], unit["fleet"]) == ("fleet", fleet) and _job(unit["source"]) in jobs)]


def _job(path):
    """The timed job that a service file is about: the last part of its name."""
    return Path(path).stem.rpartition(".")[2]


def _other_timers(state, jobs):
    """A team's folder of timed jobs without ``jobs``, without its list of what is switched off, and where one of them is a
    briefing without its list of those."""
    lists = {"DORMANT", *(["BRIEFING_EXPECTED"] if any(job.startswith("briefing-") for job in jobs) else [])}
    return {**state, "files": {name: file for name, file in state["files"].items()
                               if name not in lists and _job(name) not in jobs}}


def _only_more(old, new):
    """Whether this file wasn't there before, or this folder of skills has each one as before and others beside them."""
    if old["kind"] == "absent":
        return new["kind"] == "file"
    return old["kind"] == new["kind"] == "tree" and _but_content(old) == _but_content(
        {**new, "files": {name: file for name, file in new["files"].items() if name in old["files"]}})


#: The one tool of a bot that follows from who it is on its team: what it signs its texts with.
_SIGNATURE = "github-signature.json"


def _traded(name, old, new):
    """Whether this is what may change with a bot's place on its team: which skills it has, or its signature."""
    if name == ".claude/skills":
        return old["kind"] == new["kind"] == "tree"
    return name == "tools" and old["kind"] == new["kind"] == "tree" and _SIGNATURE in old["files"] and new == {
        **old, "files": {**old["files"], _SIGNATURE: {**old["files"][_SIGNATURE], "sha256": new["files"][_SIGNATURE]["sha256"]}}}


def _check(current, candidate, rendered, edit, package, candidate_source, splice, names, stays, joins, begins, trades,
           leaves, ends, proves):
    from .config_install import change_effect
    from .config_plan import ConfigChange

    fleet, one, jobs = edit["fleet"], joins if leaves is None else leaves, (*begins, *ends)
    expected = dict(current["fleets"])
    original = expected[fleet]
    content = original["fleet"].encode()
    proposed = splice(content)
    expected[fleet] = {**original, "fleet": proposed.decode()}
    if (current["fingerprint"] != edit["snapshot"] or expected != candidate["fleets"]
            or _digest(content) != edit["source"] or _digest(proposed) != edit["proposed"]
            or _other_units(current["units"], fleet, one, jobs, trades) != _other_units(
                candidate["units"], fleet, one, jobs, trades)):
        raise MissionConflict("other team configuration changed; recompose refused")
    manifest = original["manifest"]
    if rendered.effects.get("authored_edit") != manifest:
        raise MissionConflict("reviewed declaration is missing from publication")
    changes = [change for change in rendered.changes if change.target != manifest]
    left = Path(manifest).parent / "runtime/bots" / leaves if leaves is not None else None

    def of_the_one_that_left(target):
        return left is not None and Path(target).is_relative_to(left)

    previous = {row["target"]: row["state"] for row in current["owned_outputs"] if not of_the_one_that_left(row["target"])}
    home = Path(rendered.effects["bot_paths"][f"{fleet}/{joins}"][0]) if joins is not None else None

    def of_the_new_bot(target):
        return home is not None and Path(target).is_relative_to(home)

    own = {change.target: change for change in changes if of_the_new_bot(change.target)}
    changes = [change for change in changes if change.target not in own]
    # The builder proposes an ordinary directory only on its first creation.
    retained = {target for target, state in previous.items() if state["kind"] != "directory"}
    if retained != {change.target for change in changes if change.after["kind"] != "directory"}:
        raise MissionConflict("configuration output ownership changed; recompose refused")
    # Render the declaration here twice, in this stage. As it was: each team file must be exactly its publication. And
    # spliced: the candidate must be exactly that. So the splice is the only thing that can explain a difference.
    prior = _render(package, current, Path(manifest), content)
    spliced = _render(package, current, Path(manifest), content, proposed)
    # The checkout this stage's package reads from: its seeds sit at the checkout's top.
    source = Path(package.seeds) if package is not None else None
    checkout = Path(candidate_source) if candidate_source else None
    if not _same_shared_inputs(prior.inputs, spliced.inputs) or not _same_inputs(spliced, rendered, source, checkout):
        raise MissionConflict("configuration inputs changed during recompose")
    moved = (checkout, source) if source is not None and checkout is not None and checkout != source else None
    team = {target for target in _team_files(rendered.effects, fleet, names) if not of_the_new_bot(target)}
    was = {target for target in _team_files(prior.effects, fleet, names) if not of_the_one_that_left(target)}
    if team != was or not _as_published(prior, previous, team):
        raise MissionConflict("the team's published files differ from its declaration; recompose refused")
    # Every stamp carries its compose time, and this team's its declaration's digest too.
    stamps = {str(Path(path).parent / "runtime" / "composed.json")
              for path in rendered.effects["fleet_manifests"].values()}
    # A new bot's own service and files: nothing was there, and all of it is as this stage renders it.
    if joins is not None and (
            json.loads(json.dumps(spliced.effects["units"])) != candidate["units"]
            or any(target in previous or change.before["node"]["kind"] != "absent" for target, change in own.items())
            or {target: change.after for target, change in own.items()} != {
                target: change.after for target, change in spliced.changes.items() if of_the_new_bot(target)}):
        raise MissionConflict("the new bot differs from the reviewed change")
    # The services were compared without their content: what these hold is what this stage renders.
    if (trades or leaves is not None) and json.loads(json.dumps(spliced.effects["units"])) != candidate["units"]:
        raise MissionConflict("the team's services differ from the reviewed change")
    traded = {str(Path(rendered.effects["bot_paths"][f"{fleet}/{bot}"][0]) / name): name for bot in trades for name in names}
    handles = str(package.installation.data_root / "runtime/_host/bot-handles") if one is not None else None
    timers = str(Path(manifest).parent / "runtime/fleet/timers") if jobs else None
    for change in changes:
        if change.after["kind"] == "directory" and change.target not in previous:
            raise MissionConflict("new runtime directories require a separate update")
        old = previous[change.target]
        # Compare the frozen destination to the last publication, including managed trees.
        if old["kind"] != "directory" and change_effect(ConfigChange(change.target, change.before, old)) != "unchanged":
            raise MissionConflict("published files have local changes; recompose refused")
        ours = spliced.changes.get(change.target)
        if change.target in stamps:
            if (ours is None or _but_content(change.after) != _but_content(ours.after)
                    or _stamp(rendered.content(change), moved) != _stamp(spliced.contents[ours.after["sha256"]])):
                raise MissionConflict("a team's stamp differs from its declaration; recompose refused")
            continue
        as_ours = change.after["kind"] == "directory" or ours is not None and ours.after == change.after
        if change.target in team:
            if _but_content(change.after) != _but_content(old) and not (begins and _only_more(old, change.after)) and not (
                    change.target in traded and _traded(traded[change.target], old, change.after)):
                raise MissionConflict("team file metadata changed; recompose refused")
            if not as_ours:
                raise MissionConflict("rendered team files differ from the reviewed change")
            if stays is not None and _staying(prior, change.target, stays) != _staying(spliced, change.target, stays):
                raise MissionConflict("the reviewed change reaches further into a team file than it may")
        elif change.target == timers:
            if (not as_ours or not _as_published(prior, previous, [timers])
                    or _other_timers(change.after, jobs) != _other_timers(old, jobs)):
                raise MissionConflict("the team's timed jobs differ from the reviewed change")
        elif not as_ours or change.after != old and change.target != handles and not (
                (one is not None or trades) and _starts_later(change.target, old, prior, spliced)):
            raise MissionConflict("other generated settings changed; recompose refused")
    if proves is not None:
        proves(prior, spliced)
