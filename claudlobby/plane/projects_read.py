"""The ``setup-projects`` read: each team's projects, each bot's copy, and the repositories on this computer.

Reads only, for a connected session alone (like ``setup-requests``). The answer, exactly::

    {"version": 1,
     "teams": [{"fleet": str,
                "editable": null | "bot_projects" | "not_a_project_team" | "team_file_edited",
                "projects": [{"name": str,
                              "origin": {"local": str} | {"github": "OWNER/NAME"},
                              "merge": str, "tier": str,
                              "removable": bool,
                              "why": null | "github_project" | "project_has_bar",
                              "copies": {bot: "made" | "waiting" | "missing" | "other" | "unknown"}}],
                "change": {"state": "none" | "changing" | "done" | "failed" | "refused" | "unknown",
                           "request_id": null | uuid, "line": null | str},
                "more": bool}],
     "local": [{"name": str, "path": str, "teams": [fleet]}],
     "more": bool,
     "unread": [fleet]}

* ``teams`` lists every committed team whose declaration is under ``<root>/local/``. A project is any a
  bot of the team keeps (the union over its bots), at most 20 per team, by name; the team's own ``more``
  is true when it has others. ``unread`` names the ones that could not be read, which are not in
  ``teams``: a repository's ``teams`` cannot count them either. A team whose record does not say where its
  declaration is counts as one of these.
* ``editable`` says why the team's projects cannot be changed from the workspace, else null:
  ``bot_projects`` (a bot has a ``projects`` list of its own), ``not_a_project_team`` (no
  ``defaults.projects``) and ``team_file_edited`` (the declaration or projects.yaml on disk is not what
  was published).
* ``removable`` is false, and ``why`` says so, for a GitHub project (``github_project``: the workspace
  shows it and does not change it) and for a project a declared projects.yaml lists under its name
  (``project_has_bar``: it carries its own done bar there).
* ``copies`` is ``git_projects.copy_state`` for each bot that keeps the project.
* ``change`` reads the update record's edit slot: only a record that is this team's projects edit
  counts, and one without a ``kind`` is a mission edit, so ``none``. A record that cannot be read is
  ``unknown`` for every team, since it may be any team's. ``failed`` carries core's own
  unfinished-update line.
* ``local`` lists the bare repositories ``~/claudfather-projects/*.git`` that have a valid name, belong
  to this account, are not links and have ``main``: at most 50, and ``more`` is true past that or when
  the time budget ran out.

Time: git runs on bot-writable copies, so each call has one second inside a two second budget for the
whole read. Copies not read in time are ``unknown``; repositories not listed in time set ``more``.
"""
import os
from pathlib import Path
import stat
import time

from ..git_projects import COPY_READ_SECONDS, PROJECTS_FOLDER, ProjectGitError, branch_tip, copy_state, git_timeout
from .owner_access import AccessUnavailable

#: Projects one team lists, and repositories ``local`` lists.
TEAM_LIMIT = 20
LOCAL_LIMIT = 50
#: Seconds the whole read may take; each git call also gets at most ``COPY_READ_SECONDS``.
BUDGET_SECONDS = 2.0


class RecordUnread(Exception):
    """The update record is there and cannot be read, so whether it holds a projects edit is not known."""


def _shown(path, home):
    path = Path(path)
    try:
        return f"~/{path.relative_to(home)}"
    except ValueError:
        return str(path)


def change_record(installation, root):
    """The update record when it is a team projects edit, as ``(fleet, state, request_id, line)``, else None.

    ``changing``: not finished and no stage error. ``failed``: a stage error, or finished with health
    errors. ``refused`` and ``done`` otherwise. No record, or one that is not a projects edit, is None;
    one that cannot be read raises RecordUnread.
    """
    from ..git_update import UpdateError, _unfinished_text, read_update
    try:
        record = read_update(installation)
    except FileNotFoundError:
        return None
    except (UpdateError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RecordUnread() from exc
    edit = record.get("mission_edit") if isinstance(record, dict) else None
    if not isinstance(edit, dict) or edit.get("kind") != "projects" or not isinstance(edit.get("fleet"), str):
        return None
    line = None
    if record.get("mission_refused"):
        state = "refused"
    elif record.get("stage_error") or record.get("health_errors"):
        state, line = "failed", _unfinished_text(root, record, None)
    elif record.get("phase") == "done":
        state = "done"
    else:
        state = "changing"
    return edit["fleet"], state, record.get("request_id"), line


def _editable(item):
    """Why this team's projects cannot be changed from the workspace, else None."""
    import yaml
    try:
        authored = Path(item["manifest"]).read_bytes()
        listed = Path(item["manifest"]).with_name("projects.yaml")
        present = listed.read_bytes() if listed.is_file() else None
        frozen = item["projects"].encode() if item["projects"] is not None else None
        if authored != item["fleet"].encode() or present != frozen:
            return "team_file_edited"
        document = yaml.safe_load(authored)
    except (OSError, ValueError, AttributeError, TypeError, yaml.YAMLError):
        return "team_file_edited"
    fleet = document.get("fleet") if isinstance(document, dict) else None
    bots = fleet.get("bots") if isinstance(fleet, dict) else None
    if isinstance(bots, dict) and any(isinstance(bot, dict) and "projects" in bot for bot in bots.values()):
        return "bot_projects"
    defaults = fleet.get("defaults") if isinstance(fleet, dict) else None
    if not isinstance(defaults, dict) or not defaults.get("projects"):
        return "not_a_project_team"
    return None


def _team(root, package, fleet, item, change, unknown, deadline, home):
    from ..active_config import snapshot_context
    ctx = snapshot_context(root, fleet, item, bot=None, package=package)
    team = ctx.fleet
    changing = change is not None and change[0] == fleet and change[1] == "changing"
    kept = {}
    for bot_id in sorted(team.bots):
        for project in getattr(team.bots[bot_id], "projects", ()):
            kept.setdefault(project.name, project)
    rows = []
    for name in sorted(kept)[:TEAM_LIMIT]:
        project = kept[name]
        entry = team.projects.get(name)
        bar = entry is not None and entry.declared and not team.projects_derived
        why = "github_project" if project.github is not None else "project_has_bar" if bar else None
        tier = entry.validation.tier if entry is not None and entry.validation.tier else "review"
        origin = {"github": project.github} if project.github is not None else {"local": _shown(os.path.realpath(project.local), home)}
        copies = {bot_id: copy_state(ctx.paths.bot_runtime(bot_id), project, changing=changing, deadline=deadline)
                  for bot_id in sorted(team.bots) if any(p.name == name for p in team.bots[bot_id].projects)}
        rows.append({"name": name, "origin": origin, "merge": project.merge, "tier": tier,
                     "removable": why is None, "why": why, "copies": copies})
    shown = {"state": "unknown" if unknown else "none", "request_id": None, "line": None}
    if change is not None and change[0] == fleet:
        shown = {"state": change[1], "request_id": change[2], "line": change[3]}
    return {"fleet": fleet, "editable": _editable(item), "projects": rows, "change": shown,
            "more": len(kept) > TEAM_LIMIT}, kept


def _local(teams_projects, home, deadline):
    """The bare repositories under ``~/claudfather-projects``, as ``(rows, more)``. The deadline is
    checked for every entry; a repository whose git read fails or runs out of time is skipped, and
    the list then says there is more."""
    folder = home / PROJECTS_FOLDER
    try:
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith(".git"))
    except OSError:
        return [], False
    from ..config import PROJECT_NAME_RE
    used = {}
    for fleet, kept in teams_projects.items():
        for project in kept.values():
            if project.local is not None:
                used.setdefault(os.path.realpath(project.local), set()).add(fleet)
    rows, more = [], False
    for entry in names:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return rows, True
        name = entry[:-4]
        if not PROJECT_NAME_RE.fullmatch(name):
            continue
        path = folder / entry
        try:
            status = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
            continue
        try:
            with git_timeout(min(COPY_READ_SECONDS, remaining)):
                has_main = branch_tip(path, "main") is not None
        except ProjectGitError:
            more = True  # git ran out of time or could not run for this one: skip it
            continue
        if not has_main:
            continue
        if len(rows) == LOCAL_LIMIT:
            return rows, True
        rows.append({"name": name, "path": _shown(path, home), "teams": sorted(used.get(str(path), ()))})
    return rows, more


def read_projects(root, package):
    """The ``setup-projects`` answer (see the module text). Raises AccessUnavailable when the committed
    configuration cannot be read."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    deadline = time.monotonic() + BUDGET_SECONDS
    installation = package.installation
    try:
        snapshot = read_current_config(root, installation=installation)
    except (PlanError, OSError, ValueError, KeyError, TypeError):
        raise AccessUnavailable() from None
    home = Path.home().resolve()
    change, unknown = None, False
    try:
        change = change_record(installation, root)
    except RecordUnread:
        unknown = True
    teams, held, unread = [], {}, []
    for fleet in sorted(snapshot["fleets"]):
        item = snapshot["fleets"][fleet]
        try:
            manifest = Path(item["manifest"])
            if manifest == Path(root) / "fleet.yaml" or not manifest.is_relative_to(Path(root) / "local"):
                continue
            row, kept = _team(root, package, fleet, item, change, unknown, deadline, home)
        except Exception:
            unread.append(fleet)
            continue
        teams.append(row)
        held[fleet] = kept
    local, more = _local(held, home, deadline)
    return {"version": 1, "teams": teams, "local": local, "more": more, "unread": unread}
