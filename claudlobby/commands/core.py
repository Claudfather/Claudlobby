"""Core compositor commands still used by private composition and fleet operations."""

from __future__ import annotations

import contextlib
import json as _json
import logging
import os
from pathlib import Path

from .. import connectors, mcp_direct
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
    A check that ended before it looked for warnings leaves the file alone: 2.
    """
    if report.ended_early:
        log.error("warning baseline %s was not %s: the check ended at an error, before it looked for warnings",
                  path, "written" if write else "compared")
        return 2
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


def connector_packages(paths, fleet, g, launch):
    """What the fleet's local MCP servers start from, and the servers that name
    no package: ``(copies, downloads, unreadable)``.

    Both kinds of package are keyed on ``(runtime, spec, as_of)``, so one that
    several bots use is handled once. A copy's value is the ``(bare, version)``
    it is installed as.
    """
    copies: dict[tuple[str, str, str], tuple[str, str]] = {}
    downloads: set[tuple[str, str, str]] = set()
    unreadable: set[str] = set()
    for bot in fleet.bots.values():
        for entry in bot.mcp:
            server = connectors.find_server(paths, entry.name)
            if server is None:
                continue
            try:
                entries = server.entries
            except ValueError as exc:
                if not isinstance(exc.__cause__, _json.JSONDecodeError):
                    raise
                continue
            as_of = mcp_direct.fragment_as_of(server, paths)
            for k, v in entries.items():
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
    return copies, downloads, unreadable


def _fetch(g, absent, runtime, step, *step_args) -> tuple[str, str]:
    """``step``'s ``(outcome, detail)``. An installer this computer lacks is
    tried once and explained once, and fails only the packages that need it: a
    fleet mixing npx and uvx still gets the half it can. Every reason, of a warm,
    the daily job and an update alike, goes through the updater's redaction here."""
    from ..git_update import _redacted

    if runtime in absent:
        return "failed", f"{absent[runtime]} not found"
    try:
        outcome, detail = step(*step_args)
    except mcp_direct.InstallerMissing as e:
        absent[runtime] = str(e)
        return "failed", f"{e} not found — {g.WARM_RUNTIMES[runtime]}"
    except OSError as e:  # such as a full disk
        outcome, detail = "failed", str(e)
    return outcome, _redacted(detail)


def install_copies(paths, g, launch, copies, told, absent) -> dict:
    """Install each pinned copy that is missing. A copy that fails is told, and
    the rest install: the one installer of `host cache warm`, the daily
    `connector-copies` job and a managed update.

    ``told(label, said)`` hears ``installing`` before each copy, then
    ``present``, ``installed``, or why its servers keep npx or uvx. Returns each
    copy's outcome, `mcp_direct.install_copy`'s. A copy for another date is left
    as it is (a running server may have it open); this date's is installed
    beside it.
    """
    outcomes = {}
    for (runtime, spec, as_of), (bare, version) in sorted(copies.items()):
        label = launch.copy_label(spec, as_of)
        told(label, "installing")
        outcome, detail = _fetch(g, absent, runtime, mcp_direct.install_copy, launch,
                                 runtime, paths.root, spec, bare, version, as_of)
        if outcome == "unusable":
            detail = f"cannot run from a pinned copy ({detail}); its servers keep {runtime}"
        told(label, outcome if outcome in ("present", "installed") else detail)
        outcomes[(runtime, spec, as_of)] = outcome
    return outcomes


def install_for_update(teams, rows, save) -> None:
    """A managed update's part: the copies of every team, ``(paths, fleet)`` each.

    ``rows`` keeps each copy by its label, and ``save()`` persists it. Every
    copy has a row before any is installed, ``present`` or ``waiting``, so one
    this never reaches is still named. A row an earlier pass left with a reason
    is not tried again, but the disk decides: an installer can finish and be
    stopped before that was saved. Each team's `.env` is read for npm's and
    uv's own settings, and never reaches the next team's.
    """
    own, todo, taken = dict(os.environ), [], set()
    for paths, fleet in teams:
        g, launch = grammar(paths), mcp_direct.launcher(paths)
        copies = {}
        for (runtime, spec, as_of), pin in connector_packages(paths, fleet, g, launch)[0].items():
            label = launch.copy_label(spec, as_of)
            if label in taken:
                continue  # another team's too
            taken.add(label)
            if launch.copy_state(paths.root, runtime, *pin, as_of) is None:
                rows[label] = "installed" if rows.get(label, "present") != "present" else "present"
            elif rows.setdefault(label, "waiting") == "waiting":
                copies[(runtime, spec, as_of)] = pin
        todo.append((paths, g, launch, copies))
    save()

    def told(label: str, said: str) -> None:
        rows[label] = said
        save()

    for paths, g, launch, copies in todo:
        _load_env(paths)
        try:
            install_copies(paths, g, launch, copies, told, {})
        finally:
            os.environ.clear()
            os.environ.update(own)


def cmd_warm_cache(args, *, paths=None, fleet=None, summary=None, step=None) -> int:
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
    counts. ``step`` is the daily job's: it hears each package before its
    download starts.
    """
    paths = paths if paths is not None else _resolve_paths(args)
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

    copies, downloads, unreadable = connector_packages(paths, fleet, g, launch)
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
    absent: dict[str, str] = {}

    def told(label: str, said: str) -> None:
        if said == "installing":
            if step is not None:
                step(label)
        elif said in ("present", "installed", "would install"):
            log.info("  %s: %s", label, said)
        else:
            log.warning("  %s: %s", label, said)

    if copies:
        log.info("pinned copies for %d package(s):", len(copies))
    if args.dry_run:
        for (runtime, spec, as_of), (bare, version) in sorted(copies.items()):
            why = launch.copy_state(paths.root, runtime, bare, version, as_of)
            told(launch.copy_label(spec, as_of), "present" if why is None else
                 "would install" if why in launch.WARM_FIXES else
                 f"cannot run from a pinned copy ({why}); its servers keep {runtime}")
            if why is not None and why not in launch.WARM_FIXES:
                downloads.add((runtime, spec, as_of))
    else:
        for (runtime, spec, as_of), outcome in install_copies(
                paths, g, launch, copies, told, absent).items():
            if outcome == "failed":
                failed.add(launch.copy_label(spec, as_of))
            elif outcome == "unusable":
                # Not a failed warm: the start still works, it only keeps its
                # package manager, so that cache is filled instead.
                downloads.add((runtime, spec, as_of))

    if downloads:
        log.info("npx or uvx cache for %d package(s):", len(downloads))
    with (mcp_direct.only_cache_warm(paths.root) if downloads and not args.dry_run
          else contextlib.nullcontext()) as alone:
        for runtime, spec, as_of in sorted(downloads):
            label = launch.copy_label(spec, as_of)
            log.info("  %s (%s)", label, runtime)
            if args.dry_run:
                continue
            if not alone:
                log.warning("  %s not downloaded: another host cache warm is filling that cache", label)
                if step is None:  # the daily job tries again tomorrow: no failure to alert on
                    failed.add(label)
                continue
            told(label, "installing")
            outcome, detail = _fetch(g, absent, runtime, mcp_direct.download,
                                     g.download_argv(runtime, spec, launch.dated(runtime, as_of)))
            if outcome == "failed":
                told(label, detail)
                failed.add(label)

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
