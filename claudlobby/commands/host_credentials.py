"""Public credential diagnosis through the existing reconciler."""

from __future__ import annotations

from dataclasses import asdict

from ..command_result import CommandFailure, CommandOutput
from ..runtime_admission import runtime_provenance


def _reconcile(args) -> CommandOutput:
    from ..context import generated_selectors, resolve_context
    from ..credentials import DeclarationsUnreadable, exits_nonzero, format_report, reconcile
    from ..env_tiers import ResolverUnavailable
    from ..paths import InvalidPathSelector
    from .config_explain import unread_secret_files

    try:
        fleet, _ = generated_selectors(fleet=args.fleet, seed=args.seed)
        context = resolve_context(root=args.root, fleet=fleet, seed=args.seed)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid fleet selector") from exc
    except FileNotFoundError as exc:
        raise CommandFailure("not_found", "fleet declaration is missing") from exc
    except ValueError as exc:
        raise CommandFailure("conflict", "fleet declaration cannot be loaded") from exc
    refused = [said for bot in context.fleet.bots.values() for said in unread_secret_files(bot)]
    if refused:
        raise CommandFailure("conflict", "\n".join(refused))
    try:
        findings, scope = reconcile(context.paths, context.fleet)
    except ResolverUnavailable as exc:
        # No narrower fallback: an unreadable tier is not an empty tier.
        raise CommandFailure("unavailable", "credential tier resolution is unavailable") from exc
    except DeclarationsUnreadable as exc:
        # Nor is a bot whose declarations cannot be read one that declares nothing (#2968).
        raise CommandFailure("unavailable", str(exc)) from exc
    report = format_report(findings, scope)
    failures = sum(row.is_failure for row in findings)
    unknown = sum(row.verdict == "UNKNOWN" for row in findings)
    data = {"fleet": context.fleet.name, "scope": scope,
            "findings": [asdict(row) for row in findings],
            "failed": failures, "unknown": unknown}
    if exits_nonzero(findings):
        raise CommandFailure("conflict", f"credential reconciliation found {failures} failure(s)",
                             data=data, hint=report)
    return CommandOutput(data, lines=(report,))


def _key_lines(result) -> list[str]:
    """One line per key and level, and its bots: names and answers, never a value."""
    found = result.found
    lines = [f"{result.fleet}: {len(found.results)} key answer(s) from {found.requests} "
             f"request(s) in {found.seconds:.1f} s."]
    for group in result.report.groups:
        result_word = "not checked" if group.state == "unchecked" else group.result
        lines.append(f"  {result_word:<16} {group.named}: {group.detail} "
                     f"[{', '.join(group.bots)}]")
    if result.report.unrecorded is not None:
        lines.append(f"{result.fleet}: {result.report.unrecorded}.")
    if result.report.record_unusable is not None:
        # What became of the message, as the carrier said: never assumed sent.
        delivery = next((s.split(": ", 1)[1] for s in result.report.sent
                         if s.startswith("key_record_unusable: ")), "not sent")
        lines.append(f"{result.fleet}: the record of key problems could not be used "
                     f"({result.report.record_unusable}); the message listing the failing keys: {delivery}.")
    for notice in result.report.notices:
        lines.append(f"{result.fleet}: {notice.event}: {notice.group.named}")
    return lines


def run_check(args, *, tick: bool = False, name: str | None = None, say=_key_lines,
              record=None) -> CommandOutput:
    """The key check now, of every key or of what tests ``name``. ``say`` gives its lines, and ``record`` is what
    records the answers in place of ``key_problems.report``."""
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..context import resolve_paths
    from ..credential_check import CredentialCheckError, check_credentials
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError

    if args.seed:
        raise CommandFailure("invalid_argument", "selected credential check cannot use the seed fleet")
    try:
        root = resolve_paths(root=args.root).root
        result = check_credentials(root=root, fleet=args.fleet, name=name, record=record)
    except CredentialCheckError as exc:
        raise CommandFailure("conflict", str(exc), data={"fleet": args.fleet}) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid fleet or root selector") from exc
    except (ActivationError, PlanError, ReleaseError, OperationContextError) as exc:
        # The unit's failure alert points at its journal, so the cause goes there
        # under the refusal: an activation holding the host clears by itself (#2515).
        raise CommandFailure("conflict", "selected credential scope cannot be verified",
                             hint=str(exc)) from exc
    lines = say(result)
    if result.fleet_source_changed:
        lines.append((f"{result.fleet}: fleet.yaml differs from current configuration; this run checked "
                      "the committed roster. Apply the edit with `claudlobby config apply`. A bot or a team "
                      "added or removed by hand is not applied that way."
                      if runtime_provenance(result) else
                      f"{result.fleet}: fleet.yaml has changed since activation; this run checked "
                      "the activated roster, and the change is checked once it is activated."))
    found = result.found
    route = found.route
    failing = [g for g in result.report.groups if g.state == "failing"]
    data = {"fleet": result.fleet, "requests": found.requests, "seconds": round(found.seconds, 3),
            "keys": [asdict(row) for row in found.results],
            "alert_chat": None if route is None else {
                "sender": route.sender, "source": route.source,
                "result": route.answer.result if route.answer else None,
                "detail": route.answer.detail if route.answer else None},
            "failing": len(failing),
            "record_unusable": result.report.record_unusable,
            "unrecorded": result.report.unrecorded,
            "notices": [{"event": n.event, "problem": n.group.problem} for n in result.report.notices],
            "sent": list(result.report.sent),
            "fleet_source_changed": result.fleet_source_changed, **runtime_provenance(result)}
    if failing and not tick:
        # By hand, a key that fails is the answer: the command says so in its
        # exit code. The hourly job's messages are its alert, so the job itself
        # fails only when the check could not run.
        raise CommandFailure("conflict", f"{len(failing)} key problem(s) in {result.fleet}",
                             data=data, release_id=result.release_id, partial_lines=tuple(lines))
    return CommandOutput(data, result.release_id, tuple(lines))


def tick(args) -> int:
    """The hourly ``creds-check`` job for one fleet: the same check as
    ``host credentials check``, and its lines in the job's log."""
    from ..command_result import execute

    args.fleet = args.tick_fleet
    args.seed = None
    return execute("host.credentials.check", lambda: run_check(args, tick=True), json_output=False)


def dispatch(args) -> CommandOutput:
    if args.public_command == "host.credentials.reconcile":
        return _reconcile(args)
    if args.public_command == "host.credentials.check":
        return run_check(args)
    raise CommandFailure("invalid_argument", "unsupported credential command")
