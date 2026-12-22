"""Core compositor commands still used by private composition and fleet operations."""

from __future__ import annotations

import json as _json
import logging
from pathlib import Path

from .. import mcp_direct
from ..mcp_grammar import GrammarUnavailable, grammar
from ..composer import compose_bot, compose_fleet
from ..source_state import (
    SOURCE_ABSENT,
    probe_source,
    unreachable_line,
)
from ..validator import WARNING_CATEGORIES, render_warnings, validate, warning_summary
from ._helpers import _load_env, _load_fleet_or_exit, _resolve_paths

log = logging.getLogger("claudlobby")


def _warn_baseline_gate(report, path: Path, *, write: bool) -> int:
    """``config validate --warn-baseline``: fail only on a warning category that is
    new, or has more warnings than the baseline recorded (#1663).

    ``--strict`` fails on every warning, so a fleet that has accepted some can
    never switch it on; this is the gate such a fleet can run. It compares
    category counts, never message text, so rewording a warning cannot trip it,
    and a category that shrinks or disappears never fails. Returns 0 when
    nothing grew, 1 when a category is new or grew, and 2 when the baseline
    cannot be read or written: an unreadable baseline is not an unchanged one.
    """
    current = report.warning_categories
    if write:
        try:
            path.write_text(_json.dumps(dict(sorted(current.items())), indent=2) + "\n")
        except OSError as e:
            log.error("could not write warning baseline %s: %s", path, e)
            return 2
        log.info("wrote warning baseline %s: %s", path,
                 warning_summary(report) if report.warnings else "no warnings")
        return 0
    probe = probe_source(path)
    if probe.unreachable:
        remedy = (f"record one with `claudlobby config validate --warn-baseline {path} --write`"
                  if probe.state == SOURCE_ABSENT else "")
        log.error("%s", unreachable_line("the warning baseline", probe, remedy=remedy))
        return 2
    try:
        baseline = _json.loads(path.read_text())
    except (OSError, ValueError) as e:
        log.error("warning baseline %s could not be parsed: %s", path, e)
        return 2
    if not isinstance(baseline, dict) or not all(
        isinstance(k, str) and type(v) is int and v >= 0 for k, v in baseline.items()
    ):
        log.error("warning baseline %s is not a {category: count} map of "
                  "non-negative integers", path)
        return 2
    grew = False
    for kind in sorted(set(current) | set(baseline)):
        before, now = baseline.get(kind, 0), current.get(kind, 0)
        if now > before:
            grew = True
            log.error("%s: %s (%d → %d) — %s; its lines are tagged [%s] above",
                      "new warning category" if before == 0 else "warning category grew",
                      kind, before, now,
                      WARNING_CATEGORIES.get(kind, "not a registered category"), kind)
        elif now < before:
            log.info("warning category shrank: %s (%d → %d) — rerun with --write "
                     "to keep the lower count", kind, before, now)
    if grew:
        return 1
    log.info("warning baseline %s: no category is new or grew", path)
    return 0


def cmd_generate(args) -> int:
    from ..composer import (
        compose_fleet_timers,
        compose_host_bot_handles,
        compose_host_mention_allowlist,
        compose_host_timers,
    )

    paths = _resolve_paths(args)
    _load_env(paths)
    fleet, merged_defaults = _load_fleet_or_exit(paths)
    report = validate(fleet, paths)

    if report.has_errors:
        log.error("validation errors — refusing to generate")
        for e in report.errors:
            log.error("%s", e)
        return 1
    if args.strict and report.warnings:
        log.error("--strict: warnings count as errors — refusing to generate")
        for line in render_warnings(report):
            log.warning("%s", line)
        return 1
    for line in render_warnings(report):
        log.warning("%s", line)

    if args.bot:
        bot = fleet.bots.get(args.bot)
        if not bot:
            log.error("bot '%s' not in fleet.yaml", args.bot)
            return 1
        out = compose_bot(bot, fleet, paths)
        log.info("composed %s → %s", args.bot, out)
    else:
        out = compose_fleet(fleet, paths)
        log.info("composed %d bots → %s", len(out), paths.runtime_bots)

    # Fleet-level timer generation (after per-bot loop). Called unconditionally:
    # compose_fleet_timers early-returns cheaply (no mkdir) when nothing is
    # configured, and owns the "prune a removed stanza's stale units" reconcile
    # on that path — a caller-side guard would skip that cleanup.
    timers_dir = compose_fleet_timers(fleet, paths, merged_defaults)
    if timers_dir.is_dir():
        log.info("composed fleet timers → %s", timers_dir)

    # Host-global jobs (system.yaml host:) are platform equipment, not fleet
    # config — composed unconditionally, enrolled only by setup-system.
    host_timers_dir = compose_host_timers(paths)
    if host_timers_dir.is_dir():
        log.info("composed host timers → %s", host_timers_dir)

    # The GitHub mention guard's name list (#1019). Host-wide, so it is written
    # on every generate regardless of which fleet was named — a bot references
    # other fleets' bots constantly, and those are the mentions most likely to
    # be written by someone with no relationship to that bot.
    handles = compose_host_bot_handles(paths)
    log.info("composed bot-handle guard list → %s", handles)
    allowlist = compose_host_mention_allowlist(paths)
    log.info("composed mention allowlist → %s", allowlist)

    _warn_unresolvable_skill_refs(paths)

    # Phase 2b: the generate-time registry scan (cause=generate). NON-
    # BLOCKING: a fleet whose .env tier says PLANE_EMIT_ENABLED=0 returns
    # None (here only; activation refuses that value), and a scan failure
    # must never break a generate — the composed estate is correct with or
    # without its keyframes; the scan just records what generate produced.
    try:
        from ..plane.registry_emit import run_generate_scan
        summary = run_generate_scan(paths, fleet)
        if summary:
            log.info(
                "registry scan %s: %d entities (%d tombstoned,"
                " complete=%s) — %s",
                summary["scan_id"], summary["entities"],
                summary["tombstoned"], summary["complete"],
                summary["outcomes"])
    except Exception as exc:  # noqa: BLE001 — non-blocking by contract
        log.warning("registry scan failed (generate unaffected): %s", exc)

    return 0


def cmd_warm_cache(args, *, paths=None, fleet=None, summary=None) -> int:
    """Download what the fleet's MCP servers start from, before a bot starts them.

    A cold npx or uvx start can exceed Claude Code's 30s MCP connect budget on
    its own, so a server whose package is not downloaded yet loses on an idle
    host too, not only under a boot storm.

    This only downloads: it starts no server. One that starts from a copy (the
    connector launcher's `copy_pin`: an exact npx pin, or a dated exact uvx
    one) gets that copy installed under ``state/mcp/``, as of its fragment's
    ``_resolve_as_of`` date, and nothing else. Any other npx or uvx server, and
    one whose copy installs but cannot run, starts through npx or uvx, so its
    package is downloaded into that cache.

    Which package a server's args name is the shared grammar's answer
    (`mcp-package-grammar.py`) and which servers have a copy is the launcher's,
    so this downloads what a start looks for and what `check-npx-cache.sh`
    counts.
    """
    paths = paths if paths is not None else _resolve_paths(args)
    if args.dry_run:
        return _warm(args, paths, fleet, summary)
    with mcp_direct.only_warm(paths.root) as alone:
        if alone:
            return _warm(args, paths, fleet, summary)
    why = "another host cache warm is running in this installation, so this one downloaded nothing"
    log.error("%s; run it again when that one ends", why)
    if summary is not None:
        summary["refused"] = why
    return 1


def _warm(args, paths, fleet, summary) -> int:
    """`cmd_warm_cache`, by the one warm that runs."""
    # npm and uv read their own settings from the environment, and a fleet may
    # keep them in its `.env`; `mcp_direct.installer_env` passes on only those.
    _load_env(paths)
    if fleet is None:
        fleet, _md = _load_fleet_or_exit(paths)
    try:
        g = grammar(paths)
        launch = mcp_direct.launcher(paths)
    except (GrammarUnavailable, mcp_direct.LauncherUnavailable) as e:
        log.error("%s", e)
        return 1

    # Both keyed on (runtime, spec, as_of), so a package several bots use is
    # handled once. A copy's value is the (bare, version) it is installed as.
    copies: dict[tuple[str, str, str], tuple[str, str]] = {}
    downloads: set[tuple[str, str, str]] = set()
    unreadable: set[str] = set()
    for bot in fleet.bots.values():
        for entry in bot.mcp:
            frag_path = paths.find_library_file("mcp", entry.name, ".json")
            if frag_path is None:
                continue
            try:
                frag = _json.loads(frag_path.read_text())
            except _json.JSONDecodeError:
                continue
            as_of = mcp_direct.fragment_as_of(frag, paths, frag_path)
            for k, v in g.servers_in(frag):
                runtime = v.get("command")
                if runtime not in g.WARM_RUNTIMES or "args" not in v:
                    continue
                spec = g.package_spec(runtime, v["args"])
                if spec is None:
                    unreadable.add(f"{entry.name}:{k}")
                    continue
                pin = launch.copy_pin(g, runtime, v["args"], as_of)
                if pin is None:
                    downloads.add((runtime, spec, as_of))
                else:
                    copies[(runtime, spec, as_of)] = pin[1:]

    if unreadable:
        # Coverage honesty: these servers are NOT warmed and will pay the cold
        # cost at boot. Named rather than dropped -- the remedy is a fragment
        # edit, and nothing else on the estate would surface the gap.
        log.warning(
            "%d MCP server(s) on a cache-backed runtime name no package this "
            "can identify — not warmed: %s",
            len(unreadable),
            ", ".join(sorted(unreadable)),
        )

    packages = sorted(copies.keys() | downloads)
    if summary is not None:
        summary.update(packages=[{"package": spec, "runtime": runtime}
                                 for runtime, spec, _as_of in packages],
                       unreadable=sorted(unreadable), failed=[], dry_run=args.dry_run)

    if not packages:
        log.info("no npx- or uvx-based MCP packages found in fleet")
        return 0

    failed: set[str] = set()
    absent: set[str] = set()

    def fetch(runtime: str, label: str, step, *step_args) -> tuple[str, str]:
        """``step``'s outcome, its failure said and kept. An absent toolchain is
        said once, and fails only the packages that need it: a fleet mixing npx
        and uvx still warms the half it can."""
        outcome, detail = "failed", ""
        if runtime not in absent:
            try:
                outcome, detail = step(*step_args)
            except mcp_direct.InstallerMissing as e:
                log.error("%s not found — %s", e, g.WARM_RUNTIMES[runtime])
                absent.add(runtime)
        if outcome == "failed":
            failed.add(label)
            if detail:
                log.warning("  %s failed: %s", label, detail)
        return outcome, detail

    # A copy for another date is left as it is (a running server may have it
    # open); this date's is installed beside it.
    if copies:
        log.info("pinned copies for %d package(s):", len(copies))
    for (runtime, spec, as_of), (bare, version) in sorted(copies.items()):
        label = launch.copy_label(spec, as_of)
        if args.dry_run:
            why = launch.copy_state(paths.root, runtime, bare, version, as_of)
            outcome, detail = (("present", "") if why is None else
                               ("would install", "") if why in launch.WARM_FIXES else
                               ("unusable", why))
        else:
            outcome, detail = fetch(runtime, label, mcp_direct.install_copy, launch,
                                    runtime, paths.root, spec, bare, version, as_of)
        if outcome == "unusable":
            # Not a failed warm: the start still works, it only keeps its
            # package manager. Said, so the forgone saving is visible.
            log.warning("  %s cannot run from a pinned copy (%s); its servers keep %s",
                        label, detail, runtime)
            downloads.add((runtime, spec, as_of))
        elif outcome != "failed":
            log.info("  %s: %s", label, outcome)

    if downloads:
        log.info("npx or uvx cache for %d package(s):", len(downloads))
    for runtime, spec, as_of in sorted(downloads):
        label = launch.copy_label(spec, as_of)
        log.info("  %s (%s)", label, runtime)
        if not args.dry_run:
            fetch(runtime, label, mcp_direct.download,
                  g.download_argv(runtime, spec, launch.dated(runtime, as_of)))

    if args.dry_run:
        log.info("(dry run — no downloads)")
    elif failed:
        if summary is not None:
            summary["failed"] = sorted(failed)
        log.warning("%d of %d packages failed to warm: %s",
                    len(failed), len(packages), ", ".join(sorted(failed)))
        # Non-zero, so a caller cannot read silence as success.
        return 1
    else:
        log.info("cache warm complete")
    return 0


# Warn-only rung of the #1253 resolution gate. Deliberately NOT routed through
# the validator report: --strict escalates those to a hard refusal, and a docs
# typo blocking `generate` on a running fleet is a worse failure than the one
# being prevented. This is also the only layer that sees a fleet overlay —
# `local/*/library/` is gitignored, so CI is blind to it by design.
_REF_WARN_CAP = 10


def _warn_unresolvable_skill_refs(paths) -> None:
    from ..skill_refs import scan_composable

    try:
        findings = scan_composable(paths.base_library, paths.overlay_library)
    except Exception as exc:  # never let the advisory rung break composition
        log.debug("skill-ref scan skipped: %s", exc)
        return

    live = [f for f in findings if not f.deferred_to]
    deferred = len(findings) - len(live)
    if not live:
        return

    log.warning(
        "%d backticked /ref(s) resolve to nothing invocable (#1253) — "
        "advisory, composition continued",
        len(live),
    )
    for f in live[:_REF_WARN_CAP]:
        log.warning("  %s:%d: %s", f.path, f.lineno, f.token)
    if len(live) > _REF_WARN_CAP:
        log.warning("  ... and %d more not shown", len(live) - _REF_WARN_CAP)
    if deferred:
        log.warning("  (%d known-deferred ref(s) suppressed)", deferred)
