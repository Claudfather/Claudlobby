"""Public selected-fleet validation over the existing validator and baseline gate."""

from __future__ import annotations

from pathlib import Path
import re

from ..command_result import CommandFailure, CommandOutput, empty_fleet_conflict
from ..reference_hints import APPLY_SETTINGS


_REMEDIES = {
    "native_runtime_unqualified": "Native execution, grants and isolation still require qualification.",
    "native_render_unavailable": "Review the selected provider, equipment declarations and output locations.",
    "native_guidance_conflict": "Check for instruction overrides in the bot root or its private home.",
    "native_instructions": "Compare the selected instructions with config diff --bot and review the source.",
    "native_skills": "Review the selected skill bundles, copied resources and executable modes.",
    "native_tools": "Review the selected tools and their executable modes.",
    "native_settings": "Review the native project settings, server instances and grants.",
    "native_hooks": "Review the managed hook file and the selected service identity.",
    "orphan_unit": "Review the stale unit, then use host supervision reap-orphans --dry-run before --apply.",
    "orphan_grant": f"Remove the unowned allow rule or equip the declaring source, then ask the operator to run `{APPLY_SETTINGS}`.",
    "unsourced_grant": "Review the fleet tool_permissions.allow override and its declared source.",
    "under_grant": f"Ask the operator to run `{APPLY_SETTINGS}` so the equipped source's permission is composed.",
    "missing_external": "Restore the declared host dependency or remove its declaration.",
    "isolation_not_composed": f"Ask the operator to run `{APPLY_SETTINGS}` so the bot's deny list is composed.",
    "isolation_missing": f"Ask the operator to run `{APPLY_SETTINGS}` so the bot's deny list is composed.",
    "isolation_gap": "Review the bot's shared-config isolation and authored exemptions.",
    "isolation_env_read": "Remove the composed instruction that reads host-shared environment files.",
    "improper_path": "Review the emitted path guard and move the reference into the owned bot directory.",
    "denied_value": "Remove the denied value from authored configuration before staging.",
    "env_denied_value": "Remove the denied value from the environment tier before staging.",
    "env_bot_secret_leaked": "Move the bot secret out of the host-shared environment tier.",
    "unused_declaration": "Remove the unused declaration or equip its consumer.",
    "missing_tier_a": f"Ask the operator to run `{APPLY_SETTINGS}` so the missing setting is composed.",
    "fleet_pulse_env_inert": "Review the fleet-pulse environment declaration and its switch carrier.",
}

_AREAS = {"improper_path": "composed_bot", "denied_value": "composed_bot",
          "env_denied_value": "environment_tier", "env_bot_secret_leaked": "host_shared_env"}


def _configuration_hint(paths, error=None) -> str:
    """Only selected paths and parser coordinates; never authored scalar text."""
    mark = getattr(error, "problem_mark", None)
    location = (f"YAML syntax error at line {mark.line + 1}, column {mark.column + 1}. "
                if mark is not None and type(mark.line) is int and type(mark.column) is int else "")
    if paths is None:
        return location + "check --root, --fleet and the selected fleet.yaml; run config validate after correcting the declaration"
    source = (paths.projects_yaml if mark is not None and mark.name == str(paths.projects_yaml)
              else paths.fleet_yaml)
    return (location + f"inspect selected configuration {source} and its project/host defaults; "
            "check the required fleet.manager and local bot declarations, then rerun config validate")


def _safe_finding(f):
    from ..freshbox import _GRANT_KINDS

    row = {"bot": f.bot_id, "kind": f.kind, "severity": f.severity}
    if f.kind in _GRANT_KINDS:
        suffix = " " + _GRANT_KINDS[f.kind][1]
        if f.detail.endswith(suffix):
            row["grant"] = f.detail[:-len(suffix)]
    elif f.kind == "orphan_unit":
        unit = f.detail.partition(" —")[0]
        if re.fullmatch(r"[A-Za-z0-9_.-]+\.(?:plist|service)", unit):
            row["unit"] = unit
    if f.kind in _AREAS:
        row["area"] = _AREAS[f.kind]
    if f.kind in _REMEDIES:
        row["remedy"] = _REMEDIES[f.kind]
    return row


def _runtime_audit(args, context) -> CommandOutput:
    from ..freshbox import FAIL, INFO, WARN, audit_bot, audit_fleet, exits_nonzero

    bot = context.fleet.bots.get(args.bot) if args.bot else None
    if args.bot and bot is None:
        raise CommandFailure("not_found", "bot is not declared in the selected fleet")
    # A wrong `env:` is read as empty, so the audit of that bot would pass it without a word.
    refused = [looked.env_refusal for looked in ([bot] if bot else context.fleet.bots.values())
               if looked.env_refusal]
    if refused:
        raise CommandFailure("conflict", "\n".join(refused))
    # The former public route included host-tier ~/.env; the library default
    # does not. Preserve that explicit scope while reusing the audit owner.
    findings = (audit_bot(bot, context.fleet, context.paths, home=Path.home()) if bot else
                audit_fleet(context.fleet, context.paths, home=Path.home()))
    counts = {severity: sum(f.severity == severity for f in findings)
              for severity in (FAIL, WARN, INFO)}
    data = {"mode": "runtime", "fleet": context.fleet.name, "bot": args.bot,
            "strict": args.strict, "findings": [_safe_finding(f) for f in findings],
            "fail_count": counts[FAIL], "warning_count": counts[WARN],
            "info_count": counts[INFO]}
    # Finding details can contain paths resolved from secret env values.
    def finding_line(row):
        subject = row.get("unit") or row.get("grant")
        return (f"runtime {row['bot']}: [{row['severity']}] {row['kind']}"
                + (f" ({subject})" if subject else "")
                + (f": {row['remedy']}" if row.get("remedy") else ""))

    lines = tuple(finding_line(row) for row in data["findings"])
    lines += (f"runtime audit: {counts[FAIL]} fail, {counts[WARN]} warn, {counts[INFO]} info",)
    if exits_nonzero(findings, strict=args.strict):
        raise CommandFailure("conflict", "runtime self-containment audit has blocking findings",
                             data=data, hint="\n".join(lines))
    return CommandOutput(data, lines=lines)


def _render_inventory(context, report):
    """Summarize actual bot outputs. Never print file contents, paths from the host or exception text."""
    from .. import agent_cli, composer, config_staging

    rows, lines = [], []
    try:
        cascade = config_staging.fleet_switches(context)
    except (OSError, ValueError, RuntimeError):
        report.errors.append("Cannot render bot files. Check the selected fleet's environment tiers.")
        return rows, lines
    for bot in context.fleet.bots.values():
        row = {"bot": bot.bot_id, "agent_cli": bot.agent_cli}
        rows.append(row)
        label = f"{bot.bot_id} ({bot.agent_cli})"
        try:
            layout = agent_cli.for_bot(bot)
            preview = config_staging.preview_bot(context, bot, cascade)
            root = context.paths.bot_runtime(bot.bot_id)
            files = preview.files
            instructions = files[root / layout.instructions][0]
            settings = [name for name in layout.project_policy if root / name in files]
            skill_root = root / layout.skills
            skills = [path for path in files if path.is_relative_to(skill_root)]
            bundles = sum(path.name == "SKILL.md" and path.parent.parent == skill_root for path in skills)
            executables = sum(path.is_relative_to(root / "tools") and bool(mode & 0o111)
                              for path, (_, mode) in files.items())
        except composer.InstructionLimitExceeded as exc:
            row["state"] = "failed"
            report.errors.append(str(exc))
            continue
        except Exception:
            # A bad template or asset on one bot must not hide the other bots.
            row["state"] = "failed"
            report.errors.append(f"{label} could not render. Check model, effort, equipment and output paths.")
            continue
        row.update(state="rendered", instructions=layout.instructions, instruction_bytes=len(instructions),
                   settings=settings, skill_bundles=bundles, skill_files=len(skills),
                   executable_tools=executables, holds=list(preview.holds))
        lines.append(f"{label}  {layout.instructions} ({len(instructions)} bytes)  {', '.join(settings)}  "
                     f"skill bundles {bundles}  skill files {len(skills)}  executable tools {executables}")
        if preview.holds:
            lines.append(f"  Held for qualification: {', '.join(preview.holds)}")
    return rows, lines


def dispatch(args) -> CommandOutput:
    from ..config import EmptyFleetConfigError, NoMappingError
    from ..context import generated_selectors, load_context, resolve_paths
    from ..paths import InvalidPathSelector
    from ..validator import render_warnings, validate, warning_summary
    from ._helpers import _load_env
    from .core import _warn_baseline_gate
    import yaml

    baseline = args.warn_baseline
    if args.render and (args.runtime or baseline or args.write):
        raise CommandFailure("invalid_argument", "--render cannot be combined with --runtime, --warn-baseline or --write")
    if args.runtime and (baseline or args.write):
        raise CommandFailure("invalid_argument", "--warn-baseline and --write apply only to authored config validation")
    if args.write and not baseline:
        raise CommandFailure("invalid_argument", "--write needs --warn-baseline FILE")
    if args.bot and not args.runtime:
        raise CommandFailure("invalid_argument", "--bot needs --runtime")
    try:
        fleet, _ = generated_selectors(fleet=args.fleet, seed=args.seed)
        paths = resolve_paths(root=args.root, fleet=fleet, seed=args.seed)
    except FileNotFoundError as exc:
        raise CommandFailure("not_found", "selected fleet configuration was not found") from exc
    except RuntimeError as exc:
        raise CommandFailure("unavailable", "installed library package is unavailable",
                             hint="Run the installed claudlobby command.") from exc
    except (InvalidPathSelector, ValueError) as exc:
        raise CommandFailure("invalid_argument", "invalid root or fleet selector") from exc
    try:
        _load_env(paths)
        if args.render:
            from ..config_staging import native_context

            context = native_context(paths, requested=fleet)
        else:
            context = load_context(paths, fleet=fleet)
    except FileNotFoundError as exc:
        raise CommandFailure("not_found", "selected fleet configuration was not found") from exc
    except RuntimeError as exc:
        raise CommandFailure("unavailable", "installed library package is unavailable",
                             hint="Run the installed claudlobby command.") from exc
    except EmptyFleetConfigError as exc:
        raise empty_fleet_conflict(exc.path, exc.size) from exc
    except NoMappingError as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    except yaml.YAMLError as exc:
        raise CommandFailure("conflict", "selected fleet configuration is invalid",
                             hint=_configuration_hint(paths, exc)) from exc
    except ValueError as exc:
        raise CommandFailure("conflict", "selected fleet configuration is invalid",
                             hint=_configuration_hint(paths)) from exc

    if args.runtime:
        return _runtime_audit(args, context)

    report = validate(context.fleet, paths, check_env_lines=True)
    if args.render:
        inventory, summary = _render_inventory(context, report)
    warnings = render_warnings(report)
    data = {"mode": "authored", "fleet": context.fleet.name, "errors": list(report.errors),
            "warnings": warnings, "warning_categories": report.warning_categories,
            "error_count": len(report.errors), "warning_count": len(report.warnings),
            "strict": args.strict, "warning_baseline": baseline,
            "baseline_written": False, "notes": list(report.notes)}
    lines = (*report.errors, *warnings)
    if args.render:
        data["render"] = inventory
        data["render_scope"] = "project" if paths.package.installation is None else "managed"
        scope = ("Project preview. Service files require a managed installation."
                 if data["render_scope"] == "project" else "Managed bot preview.")
        lines = (f"{scope} No files published or bots started.", *summary, *lines)
    if report.warnings:
        lines += (warning_summary(report),)
    lines += tuple(f"note: {note}" for note in report.notes)
    findings = "\n".join(lines)
    gate = _warn_baseline_gate(report, Path(baseline), write=args.write) if baseline else 0
    data["baseline_written"] = bool(baseline and args.write and gate == 0)
    if args.strict and report.has_issues:
        raise CommandFailure("conflict", "strict validation found errors or warnings",
                             data=data, hint=findings)
    if report.has_errors:
        raise CommandFailure("conflict", "fleet configuration has validation errors",
                             data=data, hint=findings)
    if gate == 2:
        raise CommandFailure("unavailable", "warning baseline could not be read or written", data=data)
    if gate == 1:
        raise CommandFailure("conflict", "warning baseline has new or grown categories",
                             data=data, hint=findings)
    if not report.has_issues:
        lines += (f"fleet.yaml OK ({len(context.fleet.bots)} bots, {len(context.fleet.teams)} teams)",)
    return CommandOutput(data, lines=lines)
