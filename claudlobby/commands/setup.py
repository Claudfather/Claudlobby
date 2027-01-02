"""Managed Git host preparation and canonical first-fleet setup."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

from ..command_result import CommandFailure, CommandOutput
from ..dotenv import _sync_parent, _write_config  # noqa: F401  (kept importable here)
from ..reference_hints import APPLY_SETTINGS
from ..setup_observations import RUNTIME_EXECUTABLES
from ._setup_parsers import PROJECT_TEAMS, READY_MADE_TEAMS, TEMPLATES


def _root(args, *, create: bool = False) -> Path:
    if args.root is None:
        raise CommandFailure("invalid_argument", "invalid argument: an explicit --root is required")
    path = Path(args.root).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise CommandFailure("invalid_argument", "invalid argument: --root must be an absolute, real directory")
    path = path.resolve()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir() or (path / "state").resolve() != path / "state":
        raise CommandFailure("conflict", "conflict: host data root is absent or state is redirected")
    return path


def _host_setup(args) -> CommandOutput:
    if args.fleet is not None or args.seed:
        raise CommandFailure("invalid_argument", "invalid argument: host setup rejects --fleet and --seed")
    from ..bootstrap import prepare_git_installation, BundleError
    from ..standalone.resources import get_resources
    from ..supervision_inventory import Adapter, InventoryError, _catalog

    try:
        package = get_resources()
        manager, domain, directories, _, _ = _catalog(Adapter(package).catalog())
    except (RuntimeError, InventoryError, OSError) as exc:
        raise CommandFailure("unavailable", "unavailable: installed package or native user manager") from exc
    # Without jq, a start does not enter the first-run answers of a browser installation, and says nothing of it.
    missing = [binary for binary in RUNTIME_EXECUTABLES if shutil.which(binary) is None]
    if missing:
        raise CommandFailure("unavailable", "unavailable: required bot runtime executable: " + ", ".join(missing))
    root = _root(args, create=True)
    hint = "inspect the retained installation and retry host setup with the same explicit inputs"
    try:
        prepared = prepare_git_installation(Path(args.installation).expanduser(), root,
                                           remote=args.remote, ref=args.ref,
                                           interpreter=Path(args.interpreter).expanduser())
    except BlockingIOError as exc:
        raise CommandFailure("conflict", "conflict: Git preparation is already in progress",
                             retryable=True, hint=hint) from exc
    except OSError as exc:
        raise CommandFailure("unavailable", "unavailable: Git preparation filesystem or executable; partial work retained",
                             hint=hint) from exc
    except (ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, BundleError) and str(exc) in {
                "Git preparation requires an independent explicit host Python",
                "Git preparation requires an explicit trusted remote and ref"}:
            raise CommandFailure("invalid_argument", "invalid argument: " + str(exc)) from exc
        # Git/Python output and arbitrary retained metadata never enter the public result.
        raise CommandFailure("conflict", "conflict: Git preparation refused; existing installation retained",
                             hint=hint) from exc
    return CommandOutput(
        {**prepared, "root": str(root), "manager": manager, "domain": domain,
         "install_directories": [str(path) for path in directories]},
        None,
        (f"Git installation prepared at {prepared['installation']} (revision {prepared['source_revision']}).",),
    )


def _authored_config(source: Path, fleet: str) -> bytes:
    """Read the declaration and check its fleet name before anything is written."""
    import yaml

    if not source.is_file() or source.is_symlink():
        raise CommandFailure("not_found", "fleet configuration must be a regular file")
    content = source.read_bytes()
    try:
        document = yaml.safe_load(content)
    except (yaml.YAMLError, UnicodeError) as exc:
        # Parser messages can quote authored values; name only the file.
        raise CommandFailure("conflict", "conflict: fleet configuration is not readable YAML; no declaration written",
                             hint=f"correct {source} and rerun fleet setup") from exc
    body = document.get("fleet") if isinstance(document, dict) else None
    if not isinstance(body, dict):
        raise CommandFailure("conflict", "conflict: fleet configuration has no top-level fleet mapping; "
                             "no declaration written", hint=f"correct {source} and rerun fleet setup")
    if body.get("name", "unnamed-fleet") != fleet:
        raise CommandFailure("conflict", "conflict: authored fleet name differs from --fleet; no declaration written",
                             hint=f"set fleet.name in {source} to {fleet} or pass the authored name as --fleet")
    # The canonical parser decides validity from these bytes alone (no projects
    # file is read), before any declaration or update record exists. Its message
    # can quote authored values, so none of it is reported.
    from ..config import load_fleet_snapshot

    try:
        load_fleet_snapshot(source, content, None)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise CommandFailure("conflict", "conflict: fleet configuration is not valid; no declaration written",
                             hint=f"correct {source} using documentation/fleet-yaml-schema.md, then rerun fleet setup") from None
    return content


def _local_project(value, *, forbidden=(), present=True) -> Path:
    """One locally selected real directory, never a browser-supplied scope.

    ``present=False`` checks only the path's shape and its overlap with protected places, not that the
    directory exists: the workspace's starter-team read describes a project folder Launch has not made yet.
    """
    if (not isinstance(value, str) or not value or len(value) > 2048 or not value.isprintable()
            or any(char in value for char in "*?[]\\")):
        raise CommandFailure(
            "invalid_argument",
            "local project requires an explicit absolute project directory without wildcard or escape characters",
        )
    from ..config import protected_home_places

    path = Path(value)
    home = Path.home().resolve()
    protected = protected_home_places(home)
    if (not path.is_absolute() or path.resolve() != path or present and not path.is_dir()
            or path.is_symlink() or not path.is_relative_to(home) or path == home
            or any(path.is_relative_to(other) or other.is_relative_to(path) for other in (*forbidden, *protected))):
        raise CommandFailure("invalid_argument", "local project directory is absent, redirected or overlaps protected scope")
    return path


def _account_directory(value: str) -> Path:
    """An explicit local profile choice; inspect its directory, never credentials."""
    if (not isinstance(value, str) or not value or len(value) > 2048
            or not value.isprintable() or any(char in value for char in "*?[]")):
        raise CommandFailure("invalid_argument", "account directory must be one real absolute owned directory")
    path = Path(value)
    try:
        valid = (path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
                 and not path.is_symlink() and path.stat().st_uid == os.getuid())
    except (OSError, RuntimeError):
        valid = False
    if not valid:
        raise CommandFailure("invalid_argument", "account directory must be one real absolute owned directory")
    return path


def _new_project_path(name) -> Path:
    """Where a project team's new shared repository lives: ``~/claudfather-projects/<name>.git``."""
    from ..config import PROJECT_NAME_RE
    from ..git_projects import PROJECTS_FOLDER

    if not isinstance(name, str) or not PROJECT_NAME_RE.fullmatch(name):
        raise CommandFailure("invalid_argument", "this team requires --project-new NAME: a lowercase letter, "
                             "then up to 39 lowercase letters, digits or hyphens")
    return Path.home().resolve() / PROJECTS_FOLDER / f"{name}.git"


def _template_config(template: str, fleet: str, repository: str | None, goal: str | None,
                     *, project_directory: str | None = None, account_directory: str | None = None,
                     project_new: str | None = None) -> bytes:
    """Materialize the one package-owned candidate; never use a source checkout.

    Here both folders must exist and be owned; every other argument is checked by ``_template_content``."""
    if template == "local-project" and repository is None:
        project_directory = str(_local_project(project_directory))
    if template in ("local-project", *READY_MADE_TEAMS) and repository is None and account_directory is not None:
        account_directory = str(_account_directory(account_directory))
    return _template_content(template, fleet, repository, goal, project_directory=project_directory,
                             account_directory=account_directory, project_new=project_new)


def one_paragraph_goal(goal: object) -> bool:
    """The goal a team file carries: 1 to 2000 code points, no control character, no white space at either end."""
    return (isinstance(goal, str) and bool(goal.strip()) and len(goal) <= 2000 and goal == goal.strip()
            and not any(ord(char) < 32 or ord(char) == 127 for char in goal))


#: How a greeting goes out, and what its answer is. No braces: a first prompt is rendered as a template.
_OPENING = (
    "Send it with "
    "claudlobby --json message open --text TEXT --wait 540 (Bash tool timeout 600000 ms), where TEXT is your "
    "greeting on one line, under 500 characters, in single quotes. Write an apostrophe inside it the way "
    "/fleet-ops shows, and leave none out. If the command answers opening_format, rewrite the greeting by that rule "
    "and run it once more. If a message from them has already reached "
    "you, or the command answers already_opened or not_a_goalless_start, skip this. Their answer reaches you as "
    "an explicit delivered human request; acknowledge it and admit only what they ask for, as your ")
#: The lead's first prompt, added for a team started with no goal (``_template_content``). No braces: it
#: is rendered as a startup prompt (composer ``_render_startup_prompt``).
#: The lead writes the greeting itself; ``message open`` records it once, and only to the person who holds
#: this team's message grant, so a later start of the lead finds it already sent.
TEAM_KICKOFF = (
    "This team started without a goal. Before you wait, once: greet the person who started it in one or two "
    "short, plain sentences in your own words, and ask one question: what should the team work on? "
    + _OPENING + "project-team rules say.")


#: What the greeting says: who writes, and a first question. With a mission it is about that mission, so that the
#: person's first answer moves the work; the lead still starts nothing by itself. Who does the work follows it
#: (``kickoff``). ``team_from_choices._SAID_THEN`` has what stood here before.
GREETING = ("in two or three short, plain sentences in your own words. Say who you are and name the team. If the team "
            "has a mission, say in one sentence what you take it to be, and ask the one question whose answer lets the "
            "work on it begin. If it has none, ask them what they want ")


def kickoff(alone: bool) -> str:
    """The first prompt's greeting for the lead of a team made from a person's choices.

    The names that the person typed and the mission stand in the lead's instructions, not here: a person can change
    them later, and this prompt stays. ``alone``: one bot, with nobody to lead. No braces: it is rendered as a
    template.
    """
    you = "You work alone, as a team of one." if alone else "You lead this team."
    asks = "Its mission, if it has one, is there too. Do not start on it by yourself."
    return ("If your person gave you and the team names, your instructions say them. "
            f"{you} {asks} Before you wait, once: greet the person who started the team "
            f"{GREETING}{'you' if alone else 'the team'} to do first. Write each name letter for "
            "letter, with every mark. " + _OPENING + ("rules say." if alone else "team rules say."))


#: The one tool rule that lets the lead run ``message open``: the text form only (the command takes no file).
OPENING_RULE = "Bash(claudlobby --json message open --text *)"


def _template_content(template: str, fleet: str, repository: str | None, goal: str | None,
                      *, project_directory: str | None = None, account_directory: str | None = None,
                      project_new: str | None = None, package=None, goal_optional: bool = False) -> bytes:
    """The candidate's YAML from the installed template, without requiring either folder to exist.

    ``_template_config`` checks that the project folder and the account directory exist and are owned,
    then calls this, which checks every other argument. The workspace's starter-team read (``plane/starter_team.py``) calls it directly: it
    describes a team before Launch has made either folder, and writes nothing. The project path's shape
    and its overlap with protected places are still checked here. ``package``: the resources to read the
    template from (the installed package when omitted).

    ``goal_optional``: only the workspace's team start (``plane/starter_team.py``) passes it, for
    ``project-team``; every project team accepts it. The team's mission is the goal's own words; with no goal it has none, and the
    lead's first prompt also asks it to greet the person once and ask what the team should work on
    (``TEAM_KICKOFF``), through ``message open``, which only its tool rules allow.
    """
    import yaml

    from ..config import GITHUB_REPO_RE, ScopeConfig, load_fleet_snapshot
    from ..standalone.resources import get_resources

    if template not in TEMPLATES:
        raise CommandFailure("invalid_argument", "invalid argument: unsupported team template")
    if project_new is not None and template not in PROJECT_TEAMS:
        raise CommandFailure("invalid_argument", f"{template} does not accept --project-new")
    if template == "local-project":
        if repository is not None:
            raise CommandFailure("invalid_argument", "local-project does not accept --repository")
        project = _local_project(project_directory, present=False)
    elif template in READY_MADE_TEAMS:
        if repository is not None or project_directory is not None:
            raise CommandFailure("invalid_argument",
                                 f"{template} does not accept --repository or --project-directory")
        project = None
        if template in PROJECT_TEAMS:
            project = _local_project(str(_new_project_path(project_new)), present=False)
    elif project_directory is not None:
        raise CommandFailure("invalid_argument", "revenue-web-app does not accept --project-directory")
    elif account_directory is not None:
        raise CommandFailure("invalid_argument", "revenue-web-app does not accept --account-directory")
    account = account_directory
    parts = repository.split("/") if isinstance(repository, str) else []
    if template == "revenue-web-app" and not (isinstance(repository, str) and GITHUB_REPO_RE.fullmatch(repository)):
        raise CommandFailure("invalid_argument", "invalid argument: --template requires an explicit OWNER/REPO")
    goalless = goal is None and goal_optional and template in PROJECT_TEAMS
    if not goalless and not one_paragraph_goal(goal):
        raise CommandFailure("invalid_argument", "invalid argument: --template requires a single-paragraph --goal of 1–2000 characters")
    try:
        source = (package if package is not None else get_resources()).seeds / f"examples/teams/{template}/fleet.yaml"
        if source.is_symlink() or not source.is_file():
            raise ValueError("missing template")
        document = yaml.safe_load(source.read_bytes())
        body = document["fleet"]
        body["name"] = fleet
        body["service_prefix"] = f"com.claudlobby.{fleet}"
        if template in READY_MADE_TEAMS:
            if not goalless:
                body["mission"] = goal
        else:
            body["mission"] = f"Approved goal: {goal}. {body['mission']}"
        if account is not None:
            body["accounts"]["default"] = str(account)
        if template == "revenue-web-app":
            scope = ScopeConfig(org=parts[0], repos=[repository])
            body["defaults"]["scope"] = {"org": scope.org, "repos": scope.repos}
        elif template in READY_MADE_TEAMS:
            if project is not None:
                body["defaults"]["projects"] = [{"name": project_new, "origin": {"local": str(project)}, "merge": "ask"}]
            # The GitHub sign-in on this computer stays the owner's. Edit covers Write.
            gh_config = f"/{Path.home().resolve()}/.config/gh/**"
            body["defaults"]["tool_permissions"]["deny"] += [f"Read({gh_config})", f"Edit({gh_config})"]
            if goalless:
                lead = body["bots"][body["manager"]]
                lead["startup_prompt"] = f"{lead['startup_prompt']} {TEAM_KICKOFF}"
                lead.setdefault("tool_permissions", {}).setdefault("allow", []).append(OPENING_RULE)
        else:
            project_path = str(project)
            project_pattern = f"{project_path}/**"
            body["defaults"]["external_paths"] = [{"path": project_pattern, "purpose": "Locally approved project"}]
            # Claude Code anchors // at the filesystem root. Edit covers Write.
            body["defaults"]["tool_permissions"]["allow"].append(f"Read(/{project_pattern})")
            engineer_permissions = body["bots"]["engineer"].setdefault("tool_permissions", {})
            engineer_permissions.setdefault("allow", []).append(f"Edit(/{project_pattern})")
            for bot in body["bots"].values():
                bot["mounts"] = {"project": project_path}
        content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")
        load_fleet_snapshot(source, content, None)
        return content
    except (RuntimeError, OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
        raise CommandFailure("unavailable", "unavailable: installed team template; inspect the managed Git installation") from exc


def _start_project(path: Path, name: str) -> str:
    """Create the new project's shared repository, or reuse one that still holds only its starting commit."""
    from ..git_projects import ProjectGitError, ensure_local_project

    try:
        return ensure_local_project(path, name)
    except (ProjectGitError, OSError) as exc:
        if getattr(exc, "reason", None) == "project_exists":
            raise CommandFailure("conflict", f"conflict: {path} already exists and holds other work; "
                                 "no declaration written", hint="choose another --project-new name") from exc
        raise CommandFailure("unavailable", "unavailable: the new project could not be created; "
                             "no declaration written") from exc


def _flat_destination(root: Path, fleet: str) -> Path:
    """Refuse a system container or an existing nested fleet of the same name."""
    from ..paths import _find_fleet_dir

    local = root / "local"
    flat = local / fleet
    if flat.is_dir() and not flat.is_symlink() and (
            (flat / ".claudron-system").exists() or (flat / ".claudron-system").is_symlink()
            or any((child / "fleet.yaml").is_file() for child in flat.iterdir() if child.is_dir())):
        raise CommandFailure("conflict", f"conflict: {flat} is a system container, not a flat fleet; "
                             "no declaration written")
    try:
        observed = _find_fleet_dir(local, fleet) if local.is_dir() and not local.is_symlink() else None
    except (ValueError, OSError) as exc:
        raise CommandFailure("conflict", "conflict: fleet name resolves at multiple paths; no declaration written") from exc
    if observed not in (None, flat):
        raise CommandFailure("conflict", f"conflict: fleet {fleet} is already declared nested at {observed}; "
                             "no flat declaration written",
                             hint=f"edit {observed / 'fleet.yaml'} in place, then run {APPLY_SETTINGS}")
    return flat / "fleet.yaml"


def _copy_config(content: bytes, destination: Path, *, replace: bool) -> tuple[bool, bytes | None, list[Path]]:
    """Install the declaration; return (changed, prior bytes, directories created)."""
    created = []
    for directory in (destination.parent.parent, destination.parent):
        if directory.is_symlink():
            raise CommandFailure("conflict", "conflict: fleet source directory is redirected")
        if not directory.exists():
            directory.mkdir()
            created.append(directory)
    if destination.is_symlink() or destination.exists() and not destination.is_file():
        raise CommandFailure("conflict", "conflict: fleet configuration target is not a regular file")
    prior = destination.read_bytes() if destination.exists() else None
    if prior is not None:
        if prior == content:
            return False, prior, created
        if not replace:
            raise CommandFailure("conflict", "conflict: fleet configuration differs; pass --replace-config to update it")
    _write_config(destination, content, replace=replace)
    return True, prior, created


def _restore_config(destination: Path, written: bytes, prior: bytes | None, created: list[Path]) -> str:
    """Undo this run's declaration write after a pre-activation refusal only.

    A concurrent edit is left alone. Returns the declaration state reported.
    """
    try:
        if destination.is_symlink() or not destination.is_file() or destination.read_bytes() != written:
            return "changed_concurrently"
        if prior is None:
            destination.unlink()
            _sync_parent(destination)
            for directory in reversed(created):
                try:
                    directory.rmdir()  # only if still empty
                except OSError:
                    break
            return "removed"
        _write_config(destination, prior, replace=True)
        return "restored"
    except OSError:
        return "restore_failed"


def _unit_folder() -> Path:
    """The one folder where keepalive looks for a bot's unit. It does not follow XDG_CONFIG_HOME, so setup does not."""
    return Path.home() / ("Library/LaunchAgents" if sys.platform == "darwin" else ".config/systemd/user")


def _refuse_unread_unit_folder(directory: Path) -> None:
    """systemd lists `user.control` ahead of every other folder for user units, but keepalive never looks there."""
    if directory.name == "user.control":
        raise CommandFailure("invalid_argument", f"invalid argument: keepalive never looks for bots in {directory}; "
                             f"the install directory is {_unit_folder()}")


def _fleet_setup(args) -> CommandOutput:
    from ..git_update import (UpdateError, UpdateStore, _legacy_record, _prepare_update_locked, _refusal_detail,
                              apply_or_continue)
    from ..standalone.resources import get_resources
    from .operator_context import require_operator_context

    root = _root(args)
    require_operator_context()
    if not getattr(args, "install_directory", None):
        raise CommandFailure("invalid_argument", "invalid argument: --install-directory is required")
    _refuse_unread_unit_folder(Path(args.install_directory))
    if args.seed or not args.fleet or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.fleet):
        raise CommandFailure("invalid_argument", "invalid argument: fleet setup requires one exact --fleet name")
    package = get_resources()
    installation = package.installation
    if installation is None or installation.data_root != root:
        raise CommandFailure("release_mismatch", "fleet setup requires this data root's managed Git CLI")
    hint = "inspect the original operation with host update status; resume it with host update continue"
    declaration = "unchanged"
    prepared_request, why = None, ""
    try:
        # Serialize declaration authoring with update preparation. An original
        # pending operation must never be retargeted by reading new setup input.
        with UpdateStore(installation) as store:
            record = store.load()
            if record is not None:
                raise CommandFailure("conflict", "fleet setup refuses an existing update operation", hint=hint)
            if os.path.lexists(root / "state/config.json"):
                raise CommandFailure("conflict", "fleet setup supports only the first installation")
            template = getattr(args, "template", None)
            if template is not None:
                if args.config is not None:
                    raise CommandFailure("invalid_argument", "invalid argument: --config and --template are mutually exclusive")
                project = getattr(args, "project_directory", None)
                forbidden = (root, installation.directory, Path(args.install_directory).resolve())
                if template == "local-project":
                    _local_project(project, forbidden=forbidden)
                project_new = getattr(args, "project_new", None)
                if template in PROJECT_TEAMS:
                    new_project = _local_project(str(_new_project_path(project_new)), forbidden=forbidden,
                                                 present=False)
                content = _template_config(template, args.fleet, getattr(args, "repository", None), getattr(args, "goal", None),
                                           **({"project_directory": project} if project is not None else {}),
                                           **({"project_new": project_new} if project_new is not None else {}),
                                           **({"account_directory": args.account_directory} if getattr(args, "account_directory", None) is not None else {}))
            else:
                if any(getattr(args, key, None) is not None
                       for key in ("repository", "goal", "project_directory", "project_new")):
                    raise CommandFailure("invalid_argument", "invalid argument: --repository and --goal require --template")
                source = Path(args.config).expanduser().resolve(strict=True)
                content = _authored_config(source, args.fleet)
            destination = _flat_destination(root, args.fleet)
            if template is not None and os.path.lexists(destination.parent / "projects.yaml"):
                raise CommandFailure("conflict", "template target has an existing project declaration; use authored --config")
            if template in PROJECT_TEAMS:
                # Before the declaration: its bots clone this repository at their first start.
                project_state = _start_project(new_project, project_new)
            changed, prior, created = _copy_config(content, destination, replace=args.replace_config)
            declaration = "retained" if changed else "unchanged"
            try:
                record = _prepare_update_locked(store, target=package.source_revision,
                    initialization={"directory": str(Path(args.install_directory).expanduser()),
                                    "manifests": [str(destination)]}, prepare_only=True)
            except BaseException as exc:
                # This was a fresh operation. Recover its record, or roll back
                # this run's write, before releasing the original lock.
                retained = store.load()
                if retained is not None:
                    prepared_request = retained["request_id"]
                    why = _refusal_detail(store, exc)
                elif changed:
                    declaration = _restore_config(destination, content, prior, created)
                raise
            prepared_request = record["request_id"]
            result = {"update": record, "dispatch": "prepared"}
        if not getattr(args, "plan_only", False):
            result = apply_or_continue(installation, expected_request_id=prepared_request)
    except BaseException as exc:
        if isinstance(exc, CommandFailure):
            raise
        if isinstance(exc, (UpdateError, OSError, ValueError, RuntimeError)):
            raise CommandFailure("conflict", "first fleet preparation refused" + (
                                     f": {why}" if why else "; retained state requires inspection"),
                                 data={"config_declaration": declaration,
                                       **({"request_id": prepared_request} if prepared_request else {})}, hint=hint) from exc
        raise
    record = result["update"]
    prepared = getattr(args, "plan_only", False)
    project = ({"project": {"name": project_new, "path": str(new_project), "state": project_state}}
               if template in PROJECT_TEAMS else {})
    return CommandOutput({**result, "update": _legacy_record(record), "fleet": args.fleet, "config": str(destination),
                          "config_copied": changed, "source_revision": record["target"],
                          "config_fingerprint": record["config_fingerprint"], **project}, None,
                         (("First fleet prepared; resume with host update continue." if prepared else
                           "First fleet update submitted; inspect host update status."),))


def dispatch(args) -> CommandOutput:
    return _host_setup(args) if args.public_command == "host.setup" else _fleet_setup(args)
