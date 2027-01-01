"""Read declarations and composition evidence without claiming live authority.

Environment values, MCP fragments, hook commands and arbitrary grant arguments
are never rendered. Registry snapshots describe recorded declarations, not a
running process or observed permission enforcement. SQLite read-only queries may
create their own empty WAL/SHM sidecars; no SQL, configuration or enrollment is
written, and missing storage is never provisioned.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

from ..command_result import CommandFailure, CommandOutput, empty_fleet_conflict
from ..plain_words import visible

# What work on a project closes on, by its validation tier (documentation/projects-yaml-schema.md).
_CLOSES_ON = {"auto": "green CI", "review": "a reviewer's approval", "human": "the operator's approval",
              "preview": "a preview link the operator has approved"}


def _context(args):
    from ..config import EmptyFleetConfigError
    from ..context import BotNotFoundError, generated_selectors, resolve_context
    from ..paths import InvalidPathSelector
    from ..shown_text import file_of, shown_error
    import yaml

    try:
        fleet, bot = generated_selectors(fleet=args.fleet, bot=getattr(args, "bot_id", None),
                                        include_bot=args.public_command == "context.show", seed=args.seed)
        return resolve_context(root=args.root, fleet=fleet, bot=bot, seed=args.seed)
    except BotNotFoundError as exc:
        raise CommandFailure("not_found", "bot is not declared in the selected fleet",
                             hint="inspect config bots in the selected fleet") from exc
    except InvalidPathSelector as exc:
        explicit = {"root": args.root is not None, "fleet": args.fleet is not None,
                    "seed": args.seed}[exc.selector]
        raise CommandFailure("invalid_argument" if explicit else "conflict",
                             "context selector is invalid",
                             hint="check --root DATA_ROOT, --fleet FLEET and mutually exclusive --seed") from exc
    except FileNotFoundError as exc:
        raise CommandFailure("not_found", "context source was not found",
                             hint="select --root DATA_ROOT and --fleet FLEET explicitly") from exc
    except yaml.YAMLError as exc:
        raise CommandFailure("conflict", "fleet configuration is not valid YAML",
                             hint=f"{shown_error(exc)}; fix the selected {Path(file_of(exc, 'fleet.yaml')).name}") from exc
    except EmptyFleetConfigError as exc:
        raise empty_fleet_conflict(exc.path, exc.size) from exc
    except ValueError as exc:
        # Config errors may quote secret scalar values. Do not forward them.
        raise CommandFailure("conflict", "context selectors or fleet configuration are invalid",
                             hint="check the explicit root, fleet and local bot declaration, "
                                  "including the required fleet.manager") from exc


def _release(context):
    if context.paths.package.installation is not None:
        from ..active_config import runtime_read_stamp
        from ..config_plan import PlanError
        try:
            stamp = runtime_read_stamp(context.paths.root, package=context.paths.package)
        except PlanError as exc:
            raise CommandFailure(
                "conflict", "current configuration cannot be read; see claudlobby host update status") from exc
        stamp.check(context.paths.root, package=context.paths.package)
        return {"runtime_kind": "git", **stamp.provenance,
                "executing_source_revision": context.paths.package.source_revision,
                "running_source_revision": None,
                "executing_release_id": None, "executing_artifact_id": None,
                "context_release_id": None, "context_release_state": "not_applicable",
                "selected_release_id": None, "activation_status": None,
                "selection_state": "current_config", "context_matches_selection": None,
                "executing_matches_selection": None, "running_release": "unknown",
                "operational_admission": "not_checked", "diagnosis_command": "host update status"}
    return {"runtime_kind": "unmanaged", "executing_source_revision": context.paths.package.source_revision,
            "executing_release_id": None, "executing_artifact_id": None,
            "context_release_id": None, "context_release_state": "not_applicable",
            "selected_release_id": None, "activation_status": None,
            "selection_state": "managed_installation_required", "context_matches_selection": None,
            "executing_matches_selection": None, "running_release": "unknown",
            "operational_admission": "unavailable", "diagnosis_command": "host setup"}


def _composition(context):
    from ..composer import changed_manifest_inputs, read_manifest_provenance

    path = context.paths.runtime / "composed.json"
    result = {"source": str(path), "state": "absent", "composed_at": None,
              "manifest_inputs_match": None, "changed_inputs": None,
              "equipment_freshness": "not_checked"}
    provenance = read_manifest_provenance(context.paths)
    if not isinstance(provenance, dict):
        result["state"] = "unreadable" if path.exists() else "absent"
        return result
    try:
        if provenance.get("fleet") != context.fleet.name or not isinstance(provenance.get("files"), dict):
            raise ValueError("different composition context")
        changed = changed_manifest_inputs(context.fleet, context.paths, provenance)
        result.update(state="recorded", composed_at=provenance.get("composed_at"),
                      manifest_inputs_match=not changed, changed_inputs=changed)
    except (ValueError, TypeError, AttributeError):
        result["state"] = "unreadable"
    return result


def _registry(context):
    from ..plane.db import open_ro
    from ..plane.registry_read import current_entities, last_scan

    result = {"state": "unavailable", "source": "plane.registry_snapshots",
              "last_scan_at": None, "last_scan_id": None,
              "last_scan_scope": None, "last_scan_complete": None,
              "entity_count": None, "entity_counts_by_type": None,
              "meaning": "recorded declarations, not live execution"}
    conn, _ = open_ro(context.paths.root)
    if conn is None:
        return result
    try:
        with conn:
            rows = current_entities(conn, fleet=context.fleet.name)
            scan = last_scan(conn, fleet=context.fleet.name)
            result.update(state="read", last_scan_at=scan.get("occurred_at") if scan else None,
                          last_scan_id=scan.get("scan_id") if scan else None,
                          last_scan_scope=scan.get("scope") if scan else None,
                          last_scan_complete=scan.get("complete") if scan else None,
                          entity_count=len(rows),
                          entity_counts_by_type=dict(sorted(Counter(
                              row["entity_type"] for row in rows).items())))
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        result["state"] = "unreadable"
    finally:
        conn.close()
    return result


def _base(context):
    paths, fleet = context.paths, context.fleet
    return {"host": {"data_root": str(paths.root)}, "fleet": fleet.name,
            "bot": context.bot_id, "manager": fleet.manager,
            "source": {"fleet_yaml": str(paths.fleet_yaml), "source_dir": str(paths.source_dir),
                       "projects_yaml": str(paths.projects_yaml), "seed": paths.seed},
            "release": _release(context), "composition": _composition(context),
            "registry": _registry(context)}


def _file(path):
    try:
        if not path.is_file():
            return {"path": str(path), "state": "unreadable" if path.exists() else "absent", "sha256": None}
        content = path.read_bytes()
        return {"path": str(path), "state": "present", "sha256": hashlib.sha256(content).hexdigest()}
    except FileNotFoundError:
        return {"path": str(path), "state": "absent", "sha256": None}
    except OSError:
        return {"path": str(path), "state": "unreadable", "sha256": None}


def _rule(grant):
    # Even Bash arguments can contain credentials. Rule digests preserve exact
    # comparison; tool names and provenance remain useful without dumping them.
    name = grant.split("(", 1)[0]
    return {"tool": name if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.*-]*", name) else "unknown",
            "sha256": hashlib.sha256(grant.encode()).hexdigest()}


def _permissions(context, bot, settings_path):
    from ..freshbox import BASE_TOOLS, _sourced_ask_rules, _sourced_grants, classify_grants

    declared = {"allow": [_rule(value) for value in bot.tool_permissions.allow],
                "deny": [_rule(value) for value in bot.tool_permissions.deny]}
    result = {"declared_overrides": declared, "composed": {"state": "absent"},
              "enforcement": "unknown", "arguments": "withheld; exact rules identified by SHA-256"}
    if settings_path is None:
        result["composed"]["state"] = "unsupported"
        return result
    try:
        if not settings_path.is_file():
            result["composed"]["state"] = "unreadable" if settings_path.exists() else "absent"
            return result
        settings = json.loads(settings_path.read_text())
        permissions = settings.get("permissions", {})
        allow, deny = permissions.get("allow", []), permissions.get("deny", [])
        ask = permissions.get("ask", [])
        if any(not isinstance(values, list) or not all(isinstance(v, str) for v in values)
               for values in (allow, deny, ask)):
            raise ValueError("invalid permission list")
    except FileNotFoundError:
        return result
    except (OSError, ValueError, AttributeError):
        result["composed"] = {"state": "unreadable"}
        return result
    sourced = _sourced_grants(bot, context.fleet, context.paths)
    result["composed"] = {"state": "present", "source": str(settings_path),
                          "allow": [_rule(value) for value in allow],
                          "ask": [_rule(value) for value in ask],
                          "deny": [_rule(value) for value in deny],
                          "provenance_findings": [
                              {"kind": kind, "severity": severity, "rule": _rule(grant)}
                              for kind, severity, grant in classify_grants(
                                  allow, deny, sourced, set(BASE_TOOLS), set(bot.tool_permissions.allow),
                                  asked=_sourced_ask_rules(bot, context.fleet, context.paths))]}
    return result


def _precompact(bot, directory):
    """Which PreCompact hooks the bot runs (#1053), as its compose decides them.

    ``claudron_session_loop`` is the composer's own test, the one that adds the
    engine's hooks, not a read of the settings file; ``claudna_precompact_reflect``
    is the value the composer writes into ``bot.conf``. ``composed`` lists the
    ``PreCompact`` commands in the composed settings file, each named by the
    composer's own predicate and identified by SHA-256, never printed. A plugin's
    hooks and the account's own settings are not in that file.
    """
    from ..composer import _is_claudron_hook_entry, claudron_session_loop_composed

    loop = claudron_session_loop_composed(bot, directory)
    result = {"claudron_session_loop": loop,
              "claudna_precompact_reflect": bool(bot.claudna.precompact_reflect),
              "composed": {"state": "absent"}}
    settings_path = directory / ".claude/settings.local.json"
    try:
        if not settings_path.is_file():
            result["composed"]["state"] = "unreadable" if settings_path.exists() else "absent"
            return result
        groups = json.loads(settings_path.read_text()).get("hooks", {}).get("PreCompact", [])
        handlers = [handler for group in groups for handler in group.get("hooks", [])]
        if not all(isinstance(handler, dict) for handler in handlers):
            raise ValueError("invalid PreCompact hook")
    except FileNotFoundError:
        return result
    except (OSError, ValueError, AttributeError, TypeError):
        result["composed"] = {"state": "unreadable"}
        return result
    commands = [{"hook": "claudron" if _is_claudron_hook_entry({"hooks": [handler]}, "pre-compact") else "other",
                 "sha256": hashlib.sha256(handler["command"].encode()).hexdigest()
                 if isinstance(handler.get("command"), str) else None}
                for handler in handlers]
    # A composition older than its declaration: the file carries the engine's hook
    # where the compose would not add it now, or lacks it where it would.
    engine = any(item["hook"] == "claudron" for item in commands)
    result["composed"] = {"state": "present", "source": str(settings_path), "commands": commands,
                          "matches_declaration": engine == loop}
    return result


def _bot(context, bot_id, *, capabilities=False):
    from ..composer import _channel_plugins
    from ..plane.registry_emit import bot_payload

    bot, paths = context.fleet.bots[bot_id], context.paths
    projection = bot_payload(paths, context.fleet, bot, None)
    # The registry's plugins slot is not implemented; do not present its empty
    # placeholder as evidence that no plugins are configured or installed.
    equipment = {key: value for key, value in projection["equipment"].items() if key != "plugins"}
    directory = paths.bot_runtime(bot_id)
    # Previous runtime files can survive a pending change of provider.
    claude = bot.agent_cli == "claude"
    files = ("CLAUDE.md", "bot.conf", ".mcp.json", ".claude/settings.local.json") if claude else ()
    result = {"bot_id": bot_id, "name": bot.name, "display_name": bot.display_name, "made_from": bot.made_from,
              "alias": projection["alias"], "agent_cli": bot.agent_cli,
              "role": "manager" if bot_id == context.fleet.manager else "worker",
              "manager": context.fleet.manager,
              "declared": {"role": bot.role, "mission": bot.mission, "reports_to": bot.reports_to,
                           "manages": list(bot.manages or []), "expertise": list(bot.expertise),
                           "skills": list(bot.skills), "connectors": [item.name for item in bot.connectors],
                           "protocols": list(bot.protocols),
                           "tools": [item.name for item in bot.tools],
                           "fleet_plugins": list(context.fleet.plugins.required),
                           "channel_plugins": _channel_plugins(bot.channels)},
              "effective_configuration": {"equipment": equipment,
                                          "precompact": _precompact(bot, directory) if claude else None,
                                          "source": "config loader and compositor resolvers"},
              "composed": {"directory": str(directory), "files": {
                  name: _file(directory / name) for name in files}},
              "runtime_observed": {"session": "not_probed", "release": "unknown",
                                   "permission_enforcement": "unknown"}}
    if capabilities:
        settings = directory / ".claude/settings.local.json" if claude else None
        result["permissions"] = _permissions(context, bot, settings)
    return result


def _project(context, project):
    source = ("projects_yaml_or_loader_default" if project.declared
              else "derived_from_bot_mounts" if project.directory is not None
              else "derived_from_bot_projects" if project.git is not None
              else "derived_from_bot_scope" if context.fleet.projects_derived
              else "projects_yaml_or_loader_default")
    # A git project (fleet.yaml `projects`) also names its shared repository,
    # its merge setting and where each bot keeps its own copy.
    git = ({} if project.git is None else
           {"origin": project.git.origin, "merge": project.git.merge, "copy": f"projects/{project.git.name}"})
    return {"key": project.key, "title": project.title, "repos": sorted(project.repos),
            "directory": project.directory, **git, "mission_file": project.mission_file,
            "mission_base": str(context.paths.fleet_config_dir),
            "validation": {"tier": project.validation.tier, "source": source,
                           "source_path": str(context.paths.fleet_yaml if context.fleet.projects_derived or not project.declared
                                              else context.paths.projects_yaml),
                           "checks_observed": "unknown", "executed_by_this_command": False}}


def _prose(text):
    """A team's own words, on one line."""
    return visible(" ".join(text.split()))


def _own_words(bot, fleet):
    """The role and mission a bot was given. A role that only says manager or worker is left out."""
    lines = []
    if bot.role and bot.role not in ("manager", "worker"):
        lines.append(f"role: {_prose(bot.role)}")
    mission = bot.mission
    if mission and not isinstance(mission, str):  # the loader takes any value here
        lines.append("mission: not a text; see fleet.yaml.")
    elif mission and mission.strip():
        lines.append(f"mission: {_prose(mission)}")
    else:
        team = "; fleet show has the team's" if fleet.mission or fleet.mission_file else ""
        lines.append(f"mission: none of its own{team}.")
    return lines


def _project_line(item):
    folder = item["directory"]
    tier = item["validation"]["tier"]
    closes = _CLOSES_ON.get(tier) or f"{visible(tier)}, an unknown tier"
    none = "a local repository" if "local" in item.get("origin", {}) else "no repository"
    return "\t".join((visible(item["key"]), f"folder {visible(folder)}" if folder else _prose(item["title"]),
                      ", ".join(map(visible, item["repos"])) or none, f"closes on {closes}"))


def _project_details(item):
    if item["mission_file"]:
        yield f"mission file: {visible(item['mission_file'])} (under {visible(item['mission_base'])})"
    derived = item["validation"]["source"].startswith("derived_")
    yield "from fleet.yaml" if derived else "declared in projects.yaml"
    if item["directory"]:
        yield f"folder: {visible(item['directory'])}"
    if "origin" in item:  # a git project; `ask` is the one merge setting the loader takes
        origin = item["origin"]
        where = origin["local"] if "local" in origin else f"{origin['github']} on GitHub"
        yield f"origin: {visible(where)} (each bot's copy: {item['copy']}); a merge asks the owner"


def _changed_line(composition, fleet):
    """These reads show the files as they are now: say so when the bots' files were written from others."""
    if composition["manifest_inputs_match"] is not False:
        return ()
    names = [(fleet.mission_file or "the mission file") if name == "mission_file" else name
             for name in composition["changed_inputs"]]
    return (f"Changed since the bots' files were written: {', '.join(map(visible, names))}.",)


def dispatch(args) -> CommandOutput:
    context = _context(args)
    command = args.public_command
    fleet = context.fleet
    if command == "config.bots":
        # Authored inputs are useful even before the first publication.
        items = [_bot(context, name) for name in sorted(fleet.bots)]
        lines = [f"Fleet {fleet.name}"]
        lines.extend(f"{item['bot_id']}  {item['role']}  agent_cli={item['agent_cli']}  session not probed"
                     for item in items)
        return CommandOutput({"fleet": fleet.name, "items": items, "next_cursor": None}, lines=tuple(lines))
    data = {"context": _base(context)}
    lines = [f"Fleet {fleet.name}; manager {fleet.manager}; data {context.paths.root}."]
    if command == "context.show":
        lines.append(f"Bot: {context.bot_id or 'not selected'}.")
        managed = data["context"]["release"]["runtime_kind"] == "git"
        lines.append("Install: managed." if managed else "Install: not managed; see claudlobby host setup.")
    elif command == "fleet.show":
        data["fleet"] = {"name": fleet.name, "display_name": fleet.display_name, "manager": fleet.manager,
                         "workers": sorted(set(fleet.bots) - {fleet.manager}),
                         "mission": fleet.mission, "mission_file": fleet.mission_file,
                         "teams": [{"name": team.name, "manager": team.manager,
                                    "workers": list(team.workers)} for team in fleet.teams.values()]}
        if fleet.display_name:
            lines.append(f"Shown as: {fleet.display_name}")
        lines.append(f"Declared bots: {', '.join(sorted(fleet.bots))}.")
        if fleet.mission:
            lines.append(f"Declared mission: {_prose(fleet.mission)}")
        if fleet.mission_file:
            lines.append(f"Mission pointer: {visible(fleet.mission_file)}")
    elif command in {"bot.show", "bot.capabilities"}:
        data["bot"] = _bot(context, context.bot_id, capabilities=command == "bot.capabilities")
        if data["bot"]["display_name"]:
            lines.append(f"Shown as: {data['bot']['display_name']}")
        lines.append(f"{context.bot_id}  {data['bot']['role']}  agent_cli={data['bot']['agent_cli']}  "
                     "runtime permission enforcement unknown.")
        lines.extend(_own_words(fleet.bots[context.bot_id], fleet))
        equipment = data["bot"]["effective_configuration"]["equipment"]
        lines.extend(f"Effective {kind}: {', '.join(equipment[kind]) or 'none'}"
                     for kind in ("expertise", "skills", "tools", "mcp"))
        precompact = data["bot"]["effective_configuration"]["precompact"]
        if precompact is None:
            lines.append("This release cannot inspect composed settings or instructions for this CLI.")
            return CommandOutput(data, data["context"]["release"]["executing_release_id"], tuple(lines))
        if command == "bot.capabilities":
            composed = data["bot"]["permissions"]["composed"]
            lines.append(f"Composed permission settings: {composed['state']}; "
                         f"{len(composed.get('allow', []))} allow rules, {len(composed.get('ask', []))} ask rules, "
                         f"{len(composed.get('deny', []))} deny rules.")
            for key in ("ask", "deny"):
                if composed.get(key):
                    lines.append(f"Composed {key} tools: "
                                 + ", ".join(sorted({rule["tool"] for rule in composed[key]})))
        hooks = precompact["composed"]
        line = (f"PreCompact: Claudron session loop {'on' if precompact['claudron_session_loop'] else 'off'}; "
                f"clauDNA prompt {'armed' if precompact['claudna_precompact_reflect'] else 'off'}; "
                f"composed settings {hooks['state']}")
        if hooks["state"] == "present":
            line += (f", commands: {', '.join(item['hook'] for item in hooks['commands']) or 'none'}"
                     + ("" if hooks["matches_declaration"] else "; they do not match the declaration"))
        lines.append(line + ".")
        if command == "bot.show":
            from ..prompt_parts import size_lines, size_report
            size = size_report(context.fleet.bots[context.bot_id], context.fleet, context.paths,
                               full=getattr(args, "parts", False))
            data["bot"]["claude_md_size"] = size
            lines.extend(size_lines(size))
    else:
        projects = fleet.projects
        if command == "project.show":
            if args.project_id not in projects:
                raise CommandFailure("not_found", "project is not declared in the selected fleet")
            data["project"] = _project(context, projects[args.project_id])
            shown = [data["project"]]
        else:
            shown = [_project(context, projects[key]) for key in sorted(projects)]
            data.update(items=shown, next_cursor=None)
        if not shown:
            lines.append(f"Fleet {fleet.name} has no project.")
        lines.extend(map(_project_line, shown))
        if command == "project.show":
            from ..project_work import project_lines
            from .workstream import project_work

            lines.extend(_project_details(shown[0]))
            data["work"] = project_work(args, fleet.name, args.project_id)
            lines.extend(project_lines(data["work"], fleet.name))
    lines.extend(_changed_line(data["context"]["composition"], fleet))
    return CommandOutput(data, data["context"]["release"]["executing_release_id"], tuple(lines))
