"""Codex project settings for the private compositor. No trust or admission writes."""

from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from . import agent_cli, codex_lifecycle, codex_permissions, codex_startup, composer
from .config import ClaudnaConfig, SandboxConfig, TelegramConfig
from .known_values import DEFAULT_SKILL_OVERRIDES
from .path_audit import _anchor_values, _resolve_anchor_tokens, assert_bot_sources, is_safe_anchored_path


def _value(value):
    """TOML subset used here: strings, booleans, integers and string lists."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


# These are the three identity fields connector-launch reads to locate its
# managed cache and emit events. Never let a connector rename a credential
# over any of the launcher's process or routing settings.
_CONNECTOR_IDENTITY = {"CLAUDLOBBY_ROOT", "FLEET_NAME", "BOT_ID"}


def _check_name(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name)
            or name in {"PATH", "HOME", "TMPDIR", "ENV", "IFS", "BASH_ENV", "SHELL", "CDPATH"}
            or name.startswith(("LD_", "DYLD_", "PYTHON", "BOT_", "FLEET_", "CLAUDLOBBY_", "CODEX_"))):
        raise ValueError("invalid or reserved environment variable name")


def _reference(value):
    match = re.fullmatch(r"\$\{([A-Z_][A-Z0-9_]*)\}", value) if isinstance(value, str) else None
    if not match:
        raise ValueError("expected one environment variable reference")
    _check_name(match[1])
    return match[1]


def _stdio(server, directory, public_args, wrapper_vars, shipped):
    if set(server) - {"command", "type", "args", "env", "cwd"} or server.get("type", "stdio") != "stdio":
        raise ValueError("unsupported stdio settings")
    if not isinstance(server["command"], str) or not server["command"] or "$" in server["command"]:
        raise ValueError("expected a resolved command")
    args = server.get("args", [])
    if not isinstance(args, list) or not all(isinstance(x, str) for x in args):
        raise ValueError("expected a list of arguments")
    cwd = server.get("cwd", str(directory))
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or "$" in cwd:
        raise ValueError("expected a resolved working directory")
    config = dict(command=server["command"], args=args, cwd=cwd)
    refs = server.get("env", {})
    if not isinstance(refs, dict):
        raise ValueError("expected an environment map")
    names = set(wrapper_vars)
    for key in names:
        _check_name(key)
    aliases = {}
    for target, value in refs.items():
        _check_name(target)
        # Shipped fragments pin protocol versions and feature switches.
        # A local overlay cannot use that exception to inline credentials.
        if shipped and isinstance(value, str) and (value in ("true", "false") or
                (target.endswith("_VERSION") and re.fullmatch(r"v[0-9]+(?:[.][0-9]+)*", value))):
            config[f"env.{_value(target)}"] = value
            continue
        ref = _reference(value)
        names.add(ref)
        if target != ref:
            aliases[target] = ref
    # Only a whole, explicitly non-secret placeholder can become an argv
    # element. Keep literal arguments in positional parameters and never
    # interpolate them into shell source, even when one includes quotes.
    positions = {}
    for index, arg in enumerate(args, 2):
        if "$" in arg:
            if not re.fullmatch(r"\$\{[A-Z_][A-Z0-9_]*\}", arg) or arg[2:-1] not in public_args:
                raise ValueError("unsupported or secret-bearing stdio argument")
            ref = _reference(arg)
            names.add(ref)
            positions[index] = ref
    config["env_vars"] = sorted(_CONNECTOR_IDENTITY | names)
    if aliases or positions:
        if aliases.keys() & names:
            raise ValueError("overlapping environment aliases")
        exports = " ".join(f'{key}="${{{ref}-}}"' for key, ref in aliases.items())
        script = f"export {exports} && " if exports else ""
        words = ['"${' + str(i) + '}"' for i in range(1, len(args) + 2)]
        for index, ref in positions.items():
            words[index - 1] = '"${' + ref + ':?missing connector input}"'
        script += "exec " + (" ".join(words) if positions else '"$@"')
        config["command"] = "/bin/sh"
        config["args"] = ["-c", script, "connector", server["command"], *args]
    return config


def _transport(server, directory, *, public_args=(), wrapper_vars=(), shipped=False):
    """Use the fleet's resolved launcher. Keep credentials out of the file and argv."""
    if "command" in server:
        return _stdio(server, directory, public_args, wrapper_vars, shipped)
    if (set(server) - {"type", "url", "headers"} or server.get("type", "http") != "http"
            or not isinstance(server.get("url"), str)):
        raise ValueError("unsupported server transport")
    address = urlsplit(server["url"])
    if (not address.hostname or address.username is not None or address.query or address.fragment
            or "$" in server["url"] or not (address.scheme == "https" or (
                address.scheme == "http" and address.hostname in {"127.0.0.1", "localhost", "::1"}))):
        raise ValueError("expected a fixed HTTPS or loopback server URL without credentials")
    config = {"url": server["url"]}
    headers = server.get("headers", {})
    if not isinstance(headers, dict):
        raise ValueError("expected a header map")
    seen = set()
    for name, value in headers.items():
        if not isinstance(name, str) or name.lower() in seen:
            raise ValueError("invalid or duplicate header")
        seen.add(name.lower())
        if name.lower() == "authorization" and isinstance(value, str) and value.startswith("Bearer "):
            config["bearer_token_env_var"] = _reference(value[7:])
        elif re.fullmatch("[a-zA-Z0-9-]+", name):
            config[f"env_http_headers.{_value(name)}"] = _reference(value)
        else:
            raise ValueError("invalid header name")
    return config


def _tool_filter(name, tools, policy):
    """Bound wildcards to the declared inventory. Deny wins, then ask, then allow."""
    if (not isinstance(tools, list) or not tools
            or any(not isinstance(t, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", t) for t in tools)
            or len(set(tools)) != len(tools)):
        raise ValueError("a unique, finite tool inventory is required")
    prefix = f"mcp__{name}__"

    def selected(kind):
        matches = set()
        for rule in policy.get(kind, ()):
            if rule in (prefix[:-2], prefix + "*"):
                matches.update(tools)
            elif rule.startswith(prefix):
                tool = rule[len(prefix):]
                if tool not in tools:
                    raise ValueError(f"unresolved {kind} rule for this server")
                matches.add(tool)
            elif rule.startswith("mcp__") and "*" in rule.split("__")[1]:
                raise ValueError("ambiguous server wildcard")
        return matches

    denied = selected("deny")
    ask = selected("ask") - denied
    allowed = selected("allow") - denied - ask
    visible = allowed | ask
    result = {"enabled": bool(visible), "enabled_tools": sorted(visible),
              "disabled_tools": sorted(set(tools) - visible)}
    if visible:
        result.update(required=True, default_tools_approval_mode="prompt")
        for tool in sorted(allowed):
            result[f"tools.{_value(tool)}.approval_mode"] = "approve"
    return result


def _task_decisions(bot, fleet, policy):
    """Translate only the shared assignment loop in private previews.

    A native allow prefix can run outside the command sandbox. Never convert
    a blanket shell grant, an operator verb or an exact command to a prefix.
    The CLI still verifies the caller, assignment and request.
    """
    commands = codex_permissions.TASK_COMMANDS
    role = composer._resolve_fleet_ops_grants(bot, fleet)
    # The fleet-ops skill grants the reads required by the message protocol.
    # A role alone never authorizes them, nor can a read grant add a write.
    allowed = set(role).union(codex_permissions.FLEET_READS).intersection(policy.get("allow", ()))
    denied = set(policy.get("deny", ()))
    blocked = set(policy.get("ask", ())) | denied
    # The built-in operator and privilege-runner bans have disjoint verbs.
    # A more specific argument restriction or an unrecognized shell pattern
    # cannot safely be turned into an unconditional prefix allowance.
    other = blocked.difference(commands, composer.OPERATOR_ONLY_DENY, composer.WORKER_SUDO_DENY)
    # Default Git push guards cannot match a claudlobby invocation. Codex
    # cannot express the argument globs. Forbid the entire affected Git
    # prefix instead, including both forms with options before the verb.
    git_denials = []
    for verb in ("push", "-c", "-C"):
        prefix = "Bash(git push " if verb == "push" else f"Bash(git {verb} * push "
        guards = {r for r in denied if r.startswith(prefix) and r.endswith(")")}
        if guards:
            git_denials.append(("forbidden", ["git", verb]))
            other.difference_update(guards)
    if any(rule == "*" or rule.startswith("Bash") for rule in other):
        allowed.clear()
    return [("allow" if rule in allowed and rule not in blocked else "forbidden", argv)
            for rule, argv in commands.items()] + git_denials


def _rule_text(decisions):
    return "".join(f'prefix_rule(pattern={_value(argv)}, decision="{decision}")\n'
                   for decision, argv in decisions)


def _task_rules(bot, fleet, policy):
    return _rule_text(_task_decisions(bot, fleet, policy))


def _settings(bot, paths, policy, skills):
    # Legacy sandbox_mode competes with the named profile. Select the same
    # read-only policy here and in the launch arguments used before trust.
    settings = {"default_permissions": codex_permissions.PROFILE, "approval_policy": "never"}
    if bot.model is not None:
        settings["model"] = bot.model
    if bot.effort is not None:
        settings["model_reasoning_effort"] = bot.effort
    if bot.auto_compact_window != "auto":
        settings["model_auto_compact_token_limit"] = bot.auto_compact_window
    if bot.disable_nonessential_traffic:
        settings.update({"analytics.enabled": False, "feedback.enabled": False})
    settings["tui.animations"] = not bot.prefers_reduced_motion
    settings["tui.show_tooltips"] = bot.spinner_tips_enabled
    if bot.preferred_notif_channel == "notifications_disabled":
        settings["tui.notifications"] = False
    lines = [f"{key} = {_value(value)}" for key, value in settings.items()]
    lines.extend(("", codex_permissions.render(paths.root, paths.bot_runtime(bot.bot_id))))
    # Scope switches to the staged copy. Never hide a different plugin or
    # another bot's skill with a global name match.
    for name in sorted(set(bot.skill_overrides).intersection(skills)):
        state = bot.skill_overrides[name]
        if state in {"on", "off"}:
            target = paths.bot_runtime(bot.bot_id) / agent_cli.for_bot(bot).skills / name / "SKILL.md"
            lines.extend(("", "[[skills.config]]", f"path = {_value(str(target))}",
                          f'enabled = {_value(state == "on")}'))
    for name, server in composer.resolve_mcp_servers(bot, paths).items():
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or "__" in name:
                raise ValueError("missing or ambiguous instance")
            if name.replace("-", "_") == codex_permissions.TERMINAL_SERVER:
                raise ValueError("reserved Codex terminal namespace codex_tui")
            # Claude expands the install paths in argv at launch. Codex
            # takes literal arguments. Resolve only complete, audited paths
            # from this bot's layout, never from the caller's environment.
            definition = server.definition
            args = definition.get("args")
            if "command" in definition and isinstance(args, list):
                definition = dict(definition, args=[
                    _resolve_anchor_tokens(arg, _anchor_values(bot, paths))
                    if isinstance(arg, str) and is_safe_anchored_path(arg) and ".." not in arg.split("/")
                    else arg for arg in args
                ])
            table = _transport(definition, paths.bot_runtime(bot.bot_id), public_args=server.public_arguments,
                               wrapper_vars=server.wrapper_variables, shipped=server.source.shipped)
            table.update(_tool_filter(name, server.source.tools, policy))
        except ValueError as exc:
            raise ValueError(f"bot {bot.bot_id!r}: Codex connector {server.source.name} instance {name!r}: {exc}") from exc
        lines.extend(("", f"[mcp_servers.{_value(name)}]"))
        lines.extend(f"{key} = {_value(value)}" for key, value in table.items())
    return "\n".join(lines) + "\n"


def render(context, *, delay, skills, cascade):
    fleet, paths = context.fleet, context.paths
    bot = fleet.bots[context.bot_id]
    layout = agent_cli.for_bot(bot)
    layout.session_args(bot)
    assert_bot_sources(bot, fleet, paths, composer._load_bot_fragments(bot, paths))
    policy = composer.resolve_tool_permissions(bot, fleet, paths, effective_skills=skills)
    directory = paths.bot_runtime(bot.bot_id)
    files = {}
    if paths.package.installation is not None:
        files = codex_lifecycle.render_service(context, delay=delay,
                                               cascade=cascade)
    files[directory / layout.project_settings] = (_settings(bot, paths, policy, skills), 0o600)
    files[directory / layout.project_rules] = (_task_rules(bot, fleet, policy), 0o600)
    return files, settings_holds(bot, fleet, paths)


def settings_holds(bot, fleet, paths):
    # The release qualifies a build for one profile. The terminal must still
    # confirm this bot's private home and exact hook review before readiness.
    holds = profile_holds(bot, fleet, paths)
    if codex_lifecycle.qualified_binary(paths, fleet, bot.bot_id) is None:
        if bot.bot_id in fleet.manager_bots():
            holds = ("coordinator", *holds)
        return ("agent_cli", "private home and hook trust", "command and filesystem policy", *holds)
    return holds


def profile_holds(bot, fleet, paths):
    """Unsupported inherited and explicit settings for either fleet role."""
    layout = agent_cli.for_bot(bot)
    directory = paths.bot_runtime(bot.bot_id)
    holds = [key for key in ("model", "effort") if not getattr(bot, key)]
    # Managers receive the charter in AGENTS.md. A worker's pointer
    # would need read access outside the restricted project inputs.
    if fleet.mission_file and (bot.bot_id not in fleet.manager_bots()
                               or not (paths.fleet_config_dir / fleet.mission_file).is_file()):
        holds.append("fleet.mission_file")
    home = layout.private_hook_file(paths, bot.bot_id).parent
    conflicts = codex_startup.instruction_conflicts(layout, directory, home)
    if conflicts:
        holds.extend(("native_guidance_conflict", *conflicts))
    if bot.sandbox != SandboxConfig():
        holds.append("sandbox")
    if bot.account_connectors is not None:
        holds.append("account_connectors")
    if bot.telegram != TelegramConfig():
        holds.append("telegram")
    if not codex_permissions.supports_task_denials(bot.tool_permissions):
        holds.append("tool_permissions")
    if bot.claudna != ClaudnaConfig():
        holds.append("claudna")
    if bot.skill_overrides != DEFAULT_SKILL_OVERRIDES:
        holds.append("skill_overrides")
    if fleet.plugins.required:
        holds.append("plugins")
    if bot.preferred_notif_channel != "notifications_disabled":
        holds.append("preferred_notif_channel")
    for key in ("permission_mode", "dangerously_skip_permissions", "extra_flags", "model_strategy",
                "remote_control", "channels", "hooks", "env", "secret_files", "env_refusal", "connectors", "startup_prompt",
                "github_app", "git_credentials", "claudna_version", "claudron_session_loop",
                "autonomous_runner", "briefing", "public_write_guard", "heavy_slot", "credential_sources",
                "permissions", "brief_on_start", "prompt_suggestions", "projects",
                "claudron_vault_path", "external_paths", "claudosseum_tenant_id"):
        if getattr(bot, key):
            holds.append(key)
    if bot.account != "default":
        holds.append("account")
    if bot.isolation.shared_config:
        holds.append("isolation.shared_config")
    return tuple(holds)


def worker_permissions(context, read):
    """Verify staged policy against the worker's role. Never execute a rules file."""
    from .supervision import build_supervision_spec

    fleet, paths = context.fleet, context.paths
    bot = fleet.bots[context.bot_id]
    if bot.bot_id in fleet.manager_bots():
        raise ValueError("expected a worker")
    layout = agent_cli.for_bot(bot)
    directory = paths.bot_runtime(bot.bot_id)
    skills = composer.resolve_effective_skills(bot, fleet, paths, is_manager=False)
    policy = composer.resolve_tool_permissions(bot, fleet, paths, effective_skills=skills)
    decisions = _task_decisions(bot, fleet, policy)
    spec = build_supervision_spec(bot, fleet, paths)
    expected = {
        directory / layout.project_settings: _settings(bot, paths, policy, skills),
        directory / layout.project_rules: _rule_text(decisions),
        layout.private_hook_file(paths, bot.bot_id): codex_lifecycle._session_hook(spec),
    }
    for target, text in expected.items():
        if read(target) != (text.encode(), 0o600):
            raise ValueError("staged Codex policy differs from the worker's settings")
    return {"mode": "read-only", "network": False, "every_command": False,
            "allow": [" ".join(argv[2:]) for decision, argv in decisions if decision == "allow"],
            "deny": [" ".join(argv[2:] if argv[0] == "claudlobby" else argv)
                     for decision, argv in decisions if decision == "forbidden"]}
