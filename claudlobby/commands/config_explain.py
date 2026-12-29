"""Explain environment tiers and supported fleet/bot scalar origins without values."""

from __future__ import annotations

import re
from functools import reduce

from ..command_result import CommandFailure, CommandOutput


def _config_field(key, bot):
    from ..config import BotConfig, FleetConfig, _STRICT_MAPPING_FIELDS

    if key.startswith("fleet.defaults."):
        field = key.removeprefix("fleet.defaults.")
        if field in BotConfig.__dataclass_fields__:
            raise CommandFailure("unavailable", "provenance unsupported for this configuration declaration")
        raise CommandFailure("not_found", "configuration key is not a declared model field")
    if key.startswith("fleet."):
        field = key.removeprefix("fleet.")
        scope = "fleet"
    elif key.startswith("bot."):
        field = key.removeprefix("bot.")
        scope = "bot"
    elif bot and key.split(".", 1)[0] in BotConfig.__dataclass_fields__:
        field, scope = key, "bot"
    elif key in FleetConfig.__dataclass_fields__:
        field, scope = key, "fleet"
    else:
        return None
    model = BotConfig if scope == "bot" else FleetConfig
    head, dot, sub = field.partition(".")
    if head not in model.__dataclass_fields__ or (dot and sub not in _STRICT_MAPPING_FIELDS.get(head, {})):
        raise CommandFailure("not_found", "configuration key is not a declared model field")
    if head in _STRICT_MAPPING_FIELDS and not dot:
        choices = ", ".join(f"{head}.{k}" for k in _STRICT_MAPPING_FIELDS[head])
        raise CommandFailure("invalid_argument", f"{head} is a mapping — name a sub-field: {choices}")
    if scope == "bot" and not bot:
        raise CommandFailure("invalid_argument", "bot configuration requires --bot BOT")
    return scope, field


def unread_secret_files(bot) -> list[str]:
    """What `config validate` says of each `secret_files:` entry of ``bot`` that ends a read of it."""
    from dataclasses import replace

    from ..path_audit import settings_without_text

    # A secret file's path is joined to a folder, so one that holds something and is no text ends the read.
    joined = {name: path for name, path in bot.secret_files.items() if path and not isinstance(path, str)}
    return [f"bot '{found.bot_id}': {found.source} — {found.reason}: {found.shown}"
            for found in settings_without_text(replace(bot, env={}, secret_files=joined))]


def _unread(fleet, bot):
    """The sentence for what explain would read of a bot's own lines and can't, or None."""
    for one in [fleet.bots[bot]] if bot else fleet.bots.values():
        if one.env_refusal:
            return one.env_refusal
    if bot:
        return next(iter(unread_secret_files(fleet.bots[bot])), None)
    return None


def dispatch(args) -> CommandOutput:
    from ..config import NoMappingError
    from ..context import BotNotFoundError, generated_selectors, load_context, resolve_paths
    from ..env_register import ResolverUnavailable, build, exits_nonzero, format_report
    from .config_validation import _configuration_hint
    import yaml

    if args.key is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", args.key):
        raise CommandFailure("invalid_argument", "KEY must be an environment name or fleet/bot field")
    paths = None
    try:
        fleet, bot = generated_selectors(fleet=args.fleet, bot=args.bot,
                                        include_bot=True, seed=args.seed)
        paths = resolve_paths(root=args.root, fleet=fleet, seed=args.seed)
        context = load_context(paths, fleet=fleet, bot=bot)
    except BotNotFoundError as exc:
        raise CommandFailure("not_found", "bot is not declared in the selected fleet") from exc
    except FileNotFoundError as exc:
        raise CommandFailure("not_found", "selected fleet configuration was not found") from exc
    except RuntimeError as exc:
        raise CommandFailure("unavailable", "installed library package is unavailable",
                             hint="Run the installed claudlobby command.") from exc
    except yaml.YAMLError as exc:
        raise CommandFailure("conflict", "configuration or requested scope is invalid",
                             hint=_configuration_hint(paths, exc)) from exc
    except NoMappingError as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    except ValueError as exc:
        raise CommandFailure("conflict", "configuration or requested scope is invalid",
                             hint=_configuration_hint(paths)) from exc
    config_field = _config_field(args.key, bot) if args.key else None
    if config_field:
        from ..config import scalar_config_origin

        scope, field = config_field
        try:
            source, declaration = scalar_config_origin(
                paths.fleet_yaml, context.merged_defaults, field,
                bot=bot if scope == "bot" else None)
        except NotImplementedError as exc:
            raise CommandFailure("unavailable", "provenance unsupported for this configuration field") from exc
        effective = reduce(getattr, field.split("."), context.fleet.bots[bot] if scope == "bot" else context.fleet)
        key = f"{scope}.{field}"
        state = "unset" if effective is None else "set"
        data = {"fleet": context.fleet.name, "bot": bot if scope == "bot" else None,
                "key": key, "kind": "configuration", "source": source,
                "declaration": declaration, "state": state, "next_cursor": None}
        origin = (f"role default ({declaration})" if source == "role_default"
                  else declaration or "built-in default")
        return CommandOutput(data, lines=(f"{key}: {state} from {origin}",))
    if said := _unread(context.fleet, bot):
        raise CommandFailure("conflict", said)
    try:
        register = build(context.fleet, paths, bot=bot, key=args.key)
    except KeyError as exc:
        under = (context.merged_defaults or {}).get("env")
        hint = ("defaults.env gives a bot nothing; put it under the bot's env:"
                if isinstance(under, dict) and args.key in under else None)
        raise CommandFailure("not_found", "key is neither declared nor assigned in the resolved tiers",
                             hint=hint) from exc
    except ResolverUnavailable as exc:
        raise CommandFailure("unavailable", "environment tier resolver is unavailable",
                             hint="inspect claudlobby host env tiers --help") from exc

    data = {"fleet": context.fleet.name, "bot": register.bot, "key": args.key,
            "kind": "environment", "source": "authored_configuration",
            "tiers": [{"tier": tier, "path": path, "state": state}
                      for tier, path, state in register.tiers],
            "items": [row._asdict() for row in register.rows], "next_cursor": None,
            "undeclared": list(register.undeclared)}
    report = format_report(register)
    if exits_nonzero(register):
        raise CommandFailure("conflict", "an empty assignment shadows a nonempty upstream value",
                             data=data, hint=report)
    return CommandOutput(data, lines=(report,))
