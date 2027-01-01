"""claudlobby host doctor — pre-flight fleet health diagnostic.

Consolidates credential, npx-cache and supervision checks (check-npx-cache.sh,
reconcile-fleet.sh) into a single Python entry point with structured output.
It contacts no provider to test a key unless asked: the `credentials` rung reads the key
check's recorded answers, and `--live` runs that check now (#3400).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import connectors
from .claudron_compat import (
    CLAUDRON_INTEGRATION_URL,
    CLAUDRON_DOCTOR_TIMEOUT_S,
    MigrationReader,
    VaultMigrationState,
    _run as _compat_run,
    _claudron_probe,
    vault_migration_reader,
    COMPAT_FLOOR,
    PROBE_API,
    PROBE_VERB_PREFIX,
)
from .config import FleetConfig, declared_project_source, derived_project_sources
from .context import native_environment
from .paths import Paths, tmux_socket_for_bot, vault_api_available
from .reference_hints import APPLY_SETTINGS
from .validator import validate, warning_summary

log = logging.getLogger(__name__)


@dataclass
class Check:
    name: str
    status: str  # "pass", "warn", "fail"
    detail: str = ""


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)
    #: the switch table, carried alongside the checks so `format_report` can
    #: print it whole. A Check's `detail` is one line by construction and the
    #: switches are the one thing here an operator has to READ rather than
    #: scan, so the rung carries a summary and the rows ride here.
    switch_rows: list = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.checks.append(Check(name=name, status=status, detail=detail))

    @property
    def passed(self) -> list[Check]:
        return [c for c in self.checks if c.status == "pass"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == "warn"]

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def has_failures(self) -> bool:
        return bool(self.failures)


# ----------------------------------------------------------------------
# Check: environment variables
# ----------------------------------------------------------------------


def _shown(items: list[str], n: int, sep: str = ", ") -> str:
    """The first ``n`` items, and how many more there are."""
    return sep.join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def _listed(label: str, found: dict[str, list[str]]) -> str:
    """``N label: A (for x, y), B (for z)``, the first five named."""
    named = [f"{what} (for {', '.join(bots)})" for what, bots in sorted(found.items())]
    return f"{len(named)} {label}: {_shown(named, 5)}"


@dataclass(frozen=True)
class _Declared:
    """Each bot's declarations and resolved `.env` levels
    (`credentials.declared_and_resolved`), or why they could not be read. One
    doctor run reads them once, for `env-vars` and `credentials`."""

    read: dict | None
    why: str = ""


def _read_declared(fleet: FleetConfig, paths: Paths) -> _Declared:
    from .credentials import DeclarationsUnreadable, declared_and_resolved
    from .env_tiers import ResolverUnavailable

    try:
        return _Declared(declared_and_resolved(fleet, paths))
    except DeclarationsUnreadable as exc:
        # Named, rather than read as a bot that declares nothing (#2968).
        return _Declared(None, f"{exc}, so no key was read")
    except ResolverUnavailable as exc:
        # Nor is an unreadable level an empty one.
        return _Declared(None, f"the .env levels cannot be read, so no key was read: {exc}")


def check_env_vars(fleet: FleetConfig, paths: Paths, report: DoctorReport,
                   declared: _Declared | None = None) -> None:
    """Every value each bot declares it needs, resolved through the four `.env`
    levels its session starts with, host, root, fleet and the bot's own, and
    what fleet.yaml gives the bot itself.

    Missing and empty keys are reported in the same run (#1661, #1662), and
    either fails the rung: a bot runs without an empty key as without a missing
    one (`credentials.unset`, the key check's own rule). The operator's shell
    is not a level, since no bot reads it, so a value only there is still
    missing and the line says where it is.

    A channel bot's `token_env` token that no level sets counts as present
    when the channel's own `.env` holds one, since the channel and the key
    check both read it there (`key_checks.channel_token`). The line names that
    source, never the value. A tool that cannot be read is named and warns,
    since what it needs is not known.
    """
    from .credentials import unset
    from .env_tiers import IN_FLEET_YAML, place
    from .key_checks import channel_token

    declared = declared if declared is not None else _read_declared(fleet, paths)
    if declared.read is None:
        report.add("env-vars", "warn", declared.why)
        return
    names: set[str] = set()
    found: dict[str, dict[str, list[str]]] = {"missing": {}, "empty": {}}
    from_channel: dict[str, list[str]] = {}
    tools: dict[str, list[str]] = {}
    for bot_id, (declarations, values) in declared.read.items():
        for why in getattr(declarations, "unread", {}).values():
            tools.setdefault(why, []).append(bot_id)
        for decl in declarations:
            names.add(decl.name)
            res = values.get(decl.name)
            state = unset(res)
            unread = ""
            if state and decl.origin == f"telegram/{bot_id}" and bot_id in fleet.bots:
                token = channel_token(fleet.bots[bot_id])
                if token:
                    from_channel.setdefault(decl.name, []).append(bot_id)
                    continue
                unread = ", its channel's .env cannot be read" if token is None else ""
            if state == "missing":
                shell = ", set only in your shell" if os.environ.get(decl.name) else ""
                found[state].setdefault(f"{decl.name} ({decl.origin}{shell}{unread})", []).append(bot_id)
            elif state == "empty":
                where = place(res.tier, bot_id)
                where = f"under {where}" if res.tier in IN_FLEET_YAML else f"at the {where} level"
                found[state].setdefault(f"{decl.name} ({decl.origin}, set empty {where}{unread})", []).append(bot_id)
    listed = [_listed(state, keys) for state, keys in found.items() if keys]
    besides = [_listed("tool(s) that cannot be read, so which keys they need is not known", tools)] if tools else []
    besides += [_listed("token(s) read from the channel's own .env", from_channel)] if from_channel else []
    report.add("env-vars", "fail" if listed else "warn" if tools else "pass", "; ".join(
        (listed or [f"{len(names)} contracted vars present for {len(declared.read)} bot(s)"]) + besides))


# ----------------------------------------------------------------------
# Check: .env file modes
# ----------------------------------------------------------------------


def check_env_modes(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Each `.env` the fleet's bots read as they start is for its owner only.

    A file the product writes is 0600. One made by hand has the mode the shell
    gives a new file, so this rung names each that group or others can use.
    It reads modes only, never what a file holds.
    """
    from .env_tiers import ResolverUnavailable

    try:
        levels = paths.env_tiers()
    except ResolverUnavailable as exc:
        report.add("env-modes", "warn",
                   f"the .env levels cannot be read, so no file mode was checked: {exc}")
        return
    files = [level.path for level in levels if level.exists]
    files += [paths.bot_runtime(bot) / ".env" for bot in fleet.bots]
    looked, wider, unseen = 0, [], []
    for path in dict.fromkeys(files):
        try:
            found = path.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            unseen.append(f"{path} ({exc.strerror})")
            continue
        if not stat.S_ISREG(found):
            continue  # a start reads regular files only
        looked += 1
        mode = stat.S_IMODE(found)
        if mode & 0o077:
            wider.append(f"{path} (mode {mode:04o})")
    said = []
    if wider:
        said.append(f"{len(wider)} of {looked} .env file(s) not for the owner only: "
                    f"{_shown(wider, 5)}; run `chmod 600` on each")
    if unseen:
        said.append(f"{len(unseen)} .env file(s) could not be checked: {_shown(unseen, 5)}")
    if said:
        report.add("env-modes", "warn", "; ".join(said))
    else:
        report.add("env-modes", "pass",
                   f"{looked} .env file(s), each for its owner only" if looked else "no .env file to check")


# ----------------------------------------------------------------------
# Check: jq
# ----------------------------------------------------------------------


#: The oldest jq the hooks work with.
_JQ_FLOOR = (1, 6)


def check_jq(paths: Paths, report: DoctorReport) -> None:
    """The `jq` the hooks find is 1.6 or newer, which they need.

    A bot's session, and every hook in it, gets the PATH that its start builds, so `jq` is looked
    for and asked there, not on the caller's PATH. Adds no row where that PATH has no `jq`."""
    from .composer import _scheduler_tool_path

    bots_path = _scheduler_tool_path(paths)
    jq = shutil.which("jq", path=bots_path)
    if jq is None:
        return
    needs = "the hooks need jq {}.{} or newer".format(*_JQ_FLOOR)
    try:
        result = subprocess.run(["jq", "--version"], capture_output=True, text=True, timeout=10,
                                env={**os.environ, "PATH": bots_path})
        said = result.stdout if result.returncode == 0 else ""
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        said = ""
    found = re.match(r"jq-(\d+)\.(\d+)", said.strip())
    if found is None:
        report.add("jq", "warn", f"the version of {jq} could not be read; {needs}")
        return
    version = (int(found[1]), int(found[2]))
    named = f"jq {found[1]}.{found[2]} at {jq}"
    if version < _JQ_FLOOR:
        report.add("jq", "warn", f"{named}: {needs}")
    else:
        report.add("jq", "pass", named)


# ----------------------------------------------------------------------
# Check: MCP server configs resolve
# ----------------------------------------------------------------------


def check_mcp_configs(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Verify MCP fragment files exist and reference valid commands."""
    missing_frags = []
    missing_cmds = []

    for bot in fleet.bots.values():
        for entry in bot.connectors:
            if not entry.server:  # a guide alone. A name that no library has is said by ``config validate``
                continue
            server = connectors.find_server(paths, entry.name)
            try:
                entries = {} if server is None and connectors.guides(paths, [entry.name]) else server and server.entries
            except ValueError:
                entries = None
            if entries is None:
                if entry.name not in missing_frags:
                    missing_frags.append(entry.name)
                continue
            # Check that the command binary exists
            for wired in entries.values():
                cmd = wired.get("command")
                if cmd and cmd != "npx" and shutil.which(cmd) is None:
                    key = f"{entry.name}/{cmd}"
                    if key not in missing_cmds:
                        missing_cmds.append(key)

    if missing_frags:
        report.add(
            "mcp-configs",
            "fail",
            f"missing or unreadable connectors: {', '.join(missing_frags)}",
        )
    elif missing_cmds:
        report.add(
            "mcp-configs",
            "warn",
            f"commands not found: {', '.join(missing_cmds)}",
        )
    else:
        total = sum(len(connectors.wired(paths, b.connectors)) for b in fleet.bots.values())
        report.add("mcp-configs", "pass", f"{total} MCP entries resolve")


def check_mcp_packages(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Is each declared MCP package PINNED? (#1058)

    The offline half of the package check, and the half worth a doctor rung:
    it costs no network call, and on the shared library every declaration found
    dead so far was an unpinned one. Deliberately does NOT probe the registry —
    `claudlobby host doctor` is run to answer a question quickly, and the network
    signal is opt-in at compose time where its cost is a considered choice.

    WARN, never fail. An unpinned package is unverified, not broken: measured
    here, one of the three unpinned declarations on the shared library resolves
    perfectly well.
    """
    from .mcp_grammar import GrammarUnavailable, grammar

    try:
        gram = grammar(paths)
    except GrammarUnavailable:
        report.add("mcp-packages", "warn", "shared package grammar unavailable — not checked")
        return

    from . import mcp_packages as _mp

    rows = _mp.fleet_declarations(fleet, paths, gram)
    if not rows:
        report.add("mcp-packages", "pass", "no npx/uvx MCP packages declared")
        return
    unpinned = _mp.pinning_findings(rows)
    if unpinned:
        listed = ", ".join(f"{f.fragment}:{f.spec}" for f in unpinned)
        report.add(
            "mcp-packages",
            "warn",
            f"{len(unpinned)} of {len(rows)} declared packages carry NO VERSION "
            f"({listed}) — whatever the registry serves at boot is what runs",
        )
    else:
        report.add("mcp-packages", "pass", f"{len(rows)} declared packages are version-pinned")


# ----------------------------------------------------------------------
# Check: npx package cache
# ----------------------------------------------------------------------


def _npx_cache_detail(result: subprocess.CompletedProcess) -> str:
    """What the probe actually SAID, never a default standing in for it.

    `check-npx-cache.sh` writes its missing-package list to stdout, but its
    refusal — the connector launcher or the grammar beside it unreachable —
    exits 2 and writes the reason to STDERR ONLY. A stdout-only reader
    therefore renders an incomplete install as the routine "packages missing",
    sending an operator to `host cache warm` for a condition it cannot fix: the
    estate's unreachable-is-not-empty rule (`source_state.py`) inverted inside the rung
    that reports it.

    The refusal's own words are the detail, because they name the path that is
    missing; a fixed string could only ever name the class.
    """
    out = result.stdout.strip() if result.stdout else ""
    err = result.stderr.strip() if result.stderr else ""
    if result.returncode == 2:
        # A refusal names the path it could not reach, on stderr today. Read
        # either stream rather than pinning that: what must never happen is
        # this rung inventing a cause the probe did not give.
        if err:
            return err.splitlines()[0]
        if out:
            return out.splitlines()[-1]
        return "probe refused (exit 2) without saying why"
    if out:
        return out.splitlines()[-1]
    if err:
        return err.splitlines()[0]
    return f"probe failed (exit {result.returncode}) and said nothing"


def check_npx_cache(paths: Paths, report: DoctorReport) -> None:
    """Check that what the bots' MCP servers start from is downloaded: the
    pinned copies, and the npx or uvx cache for a server with none. The rung
    keeps its `npx-cache` key so an operator's muscle memory and any log grep
    still work."""
    from .composer import _scheduler_tool_path

    script = paths.lib / "check-npx-cache.sh"
    if not script.is_file():
        report.add("npx-cache", "warn", "check-npx-cache.sh not found")
        return
    try:
        result = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(paths.root),
            env={
                **os.environ,
                **native_environment(paths),
                # The jobs' PATH, where npm and uv are: the managed tools' own holds neither.
                "PATH": _scheduler_tool_path(paths),
                "FLEET_NAME": paths.fleet_name or "",
                "BOT_DIR": "",
            },
        )
        if result.returncode == 0:
            report.add("npx-cache", "pass", "every MCP server's package is downloaded (npx + uvx)")
        else:
            # Missing packages land on stdout; a refusal (exit 2) lands on
            # stderr, so the detail cannot be read from one stream alone.
            report.add("npx-cache", "warn", _npx_cache_detail(result)[:200])
    except (subprocess.TimeoutExpired, OSError) as e:
        report.add("npx-cache", "warn", f"check failed: {e}")


# ----------------------------------------------------------------------
# Check: bot services enrolled and running
# ----------------------------------------------------------------------


def _copy_attempts(fleet: FleetConfig, paths: Paths) -> dict[str, str]:
    """What the last try at a pinned copy came to, by its label: the managed
    update's own record of each copy it could not install (``step`` when it got
    to none), and the daily job's while it is at one."""
    from .commands.host_env_cache import running_download

    tried: dict[str, str] = {}
    if paths.package.installation is not None:
        from .git_update import UpdateError, read_update

        try:
            rows = (read_update(paths.package.installation) or {}).get("connectors") or {}
        except UpdateError:
            rows = {}  # `host update status` says what is wrong with it
        tried = {label: f"the last update: {' '.join(said.split())}" for label, said in rows.items()
                 if said not in ("present", "installed", "waiting", "installing")}
    running = running_download(paths.root, fleet.name)
    if "step" in running:
        tried[running["step"]] = (f"the daily job has been installing it since {running['started']}"
                                  f" (pid {running['pid']})")
    return tried


def check_mcp_launch(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """How each bot's local servers will start (#3399, 1d and 1e).

    It reads each bot's composed `.mcp.json`, because that is what the bot
    launches, and asks the connector launcher itself, through `mcp_direct`, how
    each server would start on this computer now: one that would keep npx or
    uvx is named with the reason, and a missing copy with why its last install
    failed, one composed before the launcher is named too, and so is an npx or
    uvx server with no date (a fleet's own fragment with no `_resolve_as_of`,
    or a file composed before 1e), whose dependencies resolve as of whatever
    day they install."""
    from . import mcp_direct
    from .mcp_grammar import GrammarUnavailable, grammar

    try:
        launch = mcp_direct.launcher(paths)
        g = grammar(paths)
    except (mcp_direct.LauncherUnavailable, GrammarUnavailable) as exc:
        report.add("mcp-launch", "fail", str(exc))
        return
    local = 0
    npx: list[str] = []
    before: list[str] = []
    undated: list[str] = []
    missing: set[str] = set()
    for bot in fleet.bots.values():
        try:
            composed = json.loads((paths.bot_runtime(bot.bot_id) / ".mcp.json").read_text())
        except FileNotFoundError:
            continue  # never generated: there is nothing to launch yet
        except (OSError, ValueError) as exc:
            report.add("mcp-launch", "warn",
                       f"{bot.bot_id}: .mcp.json unreadable ({exc.__class__.__name__})")
            continue
        for name, entry, why in launch.local_servers(composed.get("mcpServers")):
            if why == launch.COMPOSED_BEFORE:
                before.append(f"{bot.bot_id}/{name}")
                continue
            if entry is None:
                report.add("mcp-launch", "warn", f"{bot.bot_id}/{name}: {why}")
                continue
            local += 1
            how = launch.resolve(entry.command, entry.args, paths.root, g, entry.binary,
                                 as_of=entry.as_of)
            if how.how in g.WARM_RUNTIMES:
                npx.append(f"{bot.bot_id}/{name} ({how.how} {how.spec or 'no package'}:"
                           f" {how.reason})")
                if how.reason in launch.WARM_FIXES:
                    missing.add(launch.copy_label(how.spec, entry.as_of))
            if entry.command in g.WARM_RUNTIMES and not entry.as_of:
                undated.append(f"{bot.bot_id}/{name}")

    if before:
        report.add("mcp-launch", "warn",
                   f"{len(before)} server(s) composed before the connector launcher start as"
                   f" before until the next activation: {_shown(before, 6)}")
    if npx:
        fix = ""
        if missing:
            tried = _copy_attempts(fleet, paths)
            why = ((label, tried.get(label) or tried.get("step")) for label in sorted(missing))
            fix = ("".join(f"; {label}: {said}" for label, said in why if said)
                   + " — run `claudlobby --fleet <fleet> host cache warm` (the daily"
                   " connector-copies job also runs it)")
        report.add("mcp-launch", "warn",
                   f"{len(npx)} server(s) will start through npx or uvx, which keeps an npm or"
                   f" uv process resident beside each: {_shown(npx, 6)}{fix}")
    if undated:
        report.add("mcp-launch", "warn",
                   f"{len(undated)} npx or uvx server(s) have no date, so a new install"
                   f" resolves their dependencies as of that day: {_shown(undated, 6)} — give"
                   " the fragment a `_resolve_as_of` (library/connectors/README.md), or for a shipped"
                   " one apply the update that dates it")
    if local and not npx and not undated:
        report.add("mcp-launch", "pass",
                   f"{local} local server(s) start through the connector launcher, none through"
                   " npx or uvx")


def _never_added(fleet: FleetConfig, paths: Paths) -> list[str]:
    """Bots the team's fleet.yaml names that the applied configuration does not hold, without the one an
    unfinished update is adding now. Raises when fleet.yaml cannot be read."""
    from .config import load_fleet
    from .git_update import added_bot
    from .planned_restart import _running_update

    declared, _ = load_fleet(paths.fleet_yaml)
    adding = added_bot(_running_update(paths.root)) or {}
    return [bot for bot in declared.bots if bot not in fleet.bots
            and (fleet.name, bot) != (adding.get("fleet"), adding.get("name"))]


def _never_added_remedy(fleet: FleetConfig, added: list[str]) -> str:
    """What to do about a bot written into fleet.yaml by hand: an update refuses it, `bot add` adds it."""
    them, each = ("it", "") if len(added) == 1 else ("them", " for each")
    return (f"written in fleet.yaml but never added: {', '.join(added)} — an update refuses a bot written in "
            f"by hand; take {them} out of fleet.yaml and every team list, run `{APPLY_SETTINGS}` if anything "
            f"else there changed, then `claudlobby --fleet {fleet.name} bot add --config FILE`{each}, "
            f"where FILE holds the new bot's name and settings")


def _start_verdict(paths: Paths, label: str) -> str | None:
    """What the watchdogs' own predicates (lib-common.sh ``service_is_crash_looping`` and
    ``service_is_starting``) say of one unit: "looping", "starting", "overdue" (a start past its time),
    "over" or "none"; None when it cannot be asked."""
    from .supervision_inventory import Adapter, InventoryError

    try:
        result = Adapter(paths.package).call("svc_bot_start_loop", f"{label}.service", timeout=10)
    except (OSError, subprocess.SubprocessError, InventoryError):
        return None
    word = result.stdout.strip()
    return word if result.returncode == 0 and word in {"looping", "starting", "overdue", "over", "none"} else None


# What the service check finds, in the order it says it: each finding's level and first words.
_SERVICE_FINDINGS = (
    ("unknown", "warn", "native binding/state unverified, so whether it runs is not known: "),
    ("unreadable", "warn", "stop record cannot be read, so whether the stop was meant is not known: "),
    ("open", "warn", "bot(s) not enrolled, with a session open: "),
    ("unwritten", "fail", "bot(s) whose bot.conf is gone: "),
    ("unset", "warn", "bot(s) not enrolled: "),
    ("cannot_start", "fail", "bot(s) not starting: "),
    ("unjudged", "warn", "starting, or failing to start (which is not known): "),
    ("beside", "fail", "bot(s) enrolled but not running, beside an open session: "),
    ("down", "fail", "bot(s) enrolled but not running: "),
    ("stopping", "pass", "stopping now: "),
    ("starting", "pass", "starting now: "),
    ("restarting", "pass", "restarting for an update: "),
    ("stopped", "pass", "stopped on purpose: "),
)


def _check_installed_services(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Every bot that should run and does not, each with the command for its case (#944). Reads only."""
    import platform

    from . import planned_restart
    from .status import (_SVC_UNDETERMINED, _check_tmux_sessions, _current_service_observations,
                         _read_service_label, _recorded_stop, service_running)

    bots = list(fleet.bots)
    observed = _current_service_observations(fleet, paths, bots)
    unanswered: set[str] = set()
    live = _check_tmux_sessions(fleet, paths, bots, unanswered)
    linux = platform.system() == "Linux"
    found: dict[str, list[str]] = {}

    def say(finding: str, bot: str, *verbs: str, why: str = "") -> None:
        """One bot of a finding, with its commands in their order; a flag in a verb goes after the bot."""
        commands = []
        for verb in verbs:
            name, *flags = verb.split()
            commands.append(" ".join([f"`claudlobby --fleet {fleet.name} bot {name} {bot}", *flags]) + "`")
        said = f" ({', then '.join(commands)})" if commands else ""
        found.setdefault(finding, []).append(f"{bot}{why}{said}")

    # `bot start` asks an enrolled bot's session first and refuses "unknown" (bot_operations.py), which a
    # running unit and a Mac's job answer. `bot stop --now` does not ask, and nor does the start after it.
    stop_then_start = ("stop --now", "start")

    for bot in bots:
        seen = observed[bot]
        _, state, enrolled = seen
        bot_dir = paths.bot_runtime(bot)
        if planned_restart.active(bot_dir, paths.root):
            say("restarting", bot)
        elif state == _SVC_UNDETERMINED or enrolled is None or bot in unanswered:
            # A tmux that gave no answer is not a missing session: the bot may be at work, and a stop would cut it off.
            say("unknown", bot)
        elif not enrolled:
            if bot in live:
                say("open", bot, "status")
                continue
            recorded, record = _recorded_stop(bot_dir, False)
            if recorded == "stopped":
                reason = f": {record['reason']}" if record.get("reason") else ""
                say("stopped", bot, why=f" (by {record['by']} since {record['stopped_at']}{reason})")
            elif recorded == "unknown":
                say("unreadable", bot, "status")
            elif not (bot_dir / "bot.conf").is_file():
                say("unwritten", bot)
            else:
                say("unset", bot, "start")
        elif state == "deactivating":  # a stop or a restart runs, and `bot start` refuses until it ends
            say("stopping", bot)
        elif bot not in live and not (bot_dir / "bot.conf").is_file():
            say("unwritten", bot)
        else:
            # A unit that failed, waits to be relaunched, or reads active with no session may be failing
            # its start. On Linux the watchdogs' predicate tells a boot in progress from a loop.
            verdict = None
            if linux and (state == "activating" or (state == "active" and bot not in live)):
                verdict = _start_verdict(paths, _read_service_label(bot_dir) or f"{fleet.service_prefix}.{bot}")
            failing = (" is failing to start" if verdict == "looping"
                       else " has been starting longer than a start gets"
                       if verdict == "overdue" and state in {"activating", "active"}
                       else "" if bot in live
                       else " failed to start" if state == "failed"
                       else " ended and launchd waits to try again" if not linux and state == "activating"
                       else "")
            look = "logs" if (bot_dir / "logs" / "startup.log").is_file() else "status"
            if failing:
                # Past its time in a unit that reads active: after its log, the bot is stopped and started.
                again = stop_then_start if verdict == "overdue" and state == "active" else ()
                say("cannot_start", bot, look, *again, why=failing)
            elif verdict == "starting":
                say("starting", bot)
            elif (linux and state == "activating"
                  # launchd's launcher runs and no session is there yet: a start looks like a fault.
                  or not linux and state == "active" and bot not in live):
                say("unjudged", bot, look)
            elif bot not in live:
                # A Linux unit that is only stopped is the case `bot start` takes by itself.
                say("down", bot, *(("start",) if linux and state == "inactive" else stop_then_start))
            elif not service_running(seen, True):
                # `bot restart` takes a unit that is only stopped, and saves the session's handoff first.
                say("beside", bot, "restart" if linux and state == "inactive" else "status")

    for finding, level, words in _SERVICE_FINDINGS:
        if finding not in found:
            continue
        text = words + ", ".join(found[finding])
        if finding == "unwritten":
            text += f" — `{APPLY_SETTINGS}` writes it again"
        report.add("services", level, text)
    try:
        added = _never_added(fleet, paths)
    except Exception:  # noqa: BLE001 — a health command says what it cannot read and goes on
        report.add("services", "warn", "fleet.yaml cannot be loaded, so whether it names a bot that was "
                                       "never added is not known")
        added = []
    if added:
        report.add("services", "warn", _never_added_remedy(fleet, added))

    if all(check.status == "pass" for check in report.checks if check.name == "services"):
        away = sum(len(found.get(key, ())) for key in ("stopping", "starting", "restarting", "stopped"))
        stopped = len(found.get("stopped", ()))
        note = f", {stopped} stopped on purpose" if stopped else ""
        report.add("services", "pass",
                   f"{len(bots) - away} bot(s) observed enrolled and running{note}; process source revision unobserved")


def check_services(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Check systemd/launchd enrollment and tmux session presence per bot."""
    import platform

    if paths.package.installation is not None:
        _check_installed_services(fleet, paths, report)
        return

    is_linux = platform.system() == "Linux"
    is_mac = platform.system() == "Darwin"
    down = []
    not_enrolled = []
    misconfigured = []

    for bot_id, bot in fleet.bots.items():
        service_name = f"{fleet.service_prefix}.{bot_id}"
        # Resolve the bot's per-bot tmux socket from its bot.conf via the SSOT
        # resolver (honors TMUX_SOCKET/BOT_SERVICE) rather than reconstructing it
        # from service_name — so the diagnostic checks the socket start-bot.sh
        # actually binds. In a fleet context (FLEET_NAME set) the resolver
        # fail-fasts on a bot.conf with no socket field; record that as a finding
        # (don't hide the misconfig) and fall back to service_name so the liveness
        # probe still runs rather than aborting the whole sweep.
        try:
            socket = tmux_socket_for_bot(paths.bot_runtime(bot_id)) or service_name
        except ValueError:
            misconfigured.append(bot_id)
            socket = service_name

        # Check tmux session
        tmux_ok = False
        try:
            result = subprocess.run(
                # Each bot runs on its own tmux server (-L <socket>); a
                # default-socket check is blind.
                ["tmux", "-L", socket, "has-session", "-t", bot_id],
                capture_output=True,
                timeout=5,
            )
            tmux_ok = result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        # Check service enrollment
        enrolled = False
        if is_linux:
            try:
                result = subprocess.run(
                    ["systemctl", "--user", "is-enabled", service_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                enrolled = result.returncode == 0
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
        elif is_mac:
            plist = Path.home() / "Library" / "LaunchAgents" / f"{service_name}.plist"
            enrolled = plist.is_file()

        if not enrolled:
            not_enrolled.append(bot_id)
        elif not tmux_ok:
            down.append(bot_id)

    if down:
        report.add(
            "services",
            "fail",
            f"{len(down)} bot(s) enrolled but not running: {', '.join(down)}",
        )
    if not_enrolled:
        report.add(
            "services",
            "warn",
            f"{len(not_enrolled)} bot(s) not enrolled: {', '.join(not_enrolled)}",
        )
    if not down and not not_enrolled:
        report.add("services", "pass", f"{len(fleet.bots)} bot(s) enrolled and running")

    if misconfigured:
        report.add(
            "bot-sockets",
            "fail",
            f"{len(misconfigured)} bot(s) with no resolvable tmux socket "
            f"(bot.conf missing TMUX_SOCKET/BOT_SERVICE — regenerate): "
            f"{', '.join(misconfigured)}",
        )


# ----------------------------------------------------------------------
# Check: the fleet's keys, as the key check answered
# ----------------------------------------------------------------------


def _key_rung(groups) -> tuple[str, str]:
    """The rung's status and what it names, from the key check's answers
    grouped as the job groups them (`key_problems.group_results`): each failing
    key with its bots, each key with no answer, and how many work or have no
    check, which is another thing than a key that no test has covered yet
    (`_not_recorded`). A failing key fails the rung; a key with no answer warns,
    since no answer is no evidence the key is dead."""
    def line(g) -> str:
        return f"{g.named}: {g.result}" + (f", {g.detail}" if g.detail else "")

    failing = [g for g in groups if g.state == "failing"]
    unverified = [g for g in groups if g.state == "unverified"]
    parts = []
    if failing:
        parts.append(f"{len(failing)} failing: " + "; ".join(
            f"{line(g)} [{', '.join(g.affected)}]" for g in failing))
    if unverified:
        parts.append(f"{len(unverified)} without an answer: " + "; ".join(map(line, unverified)))
    parts.append(f"{sum(g.state == 'works' for g in groups)} work, "
                 f"{sum(g.state == 'unchecked' for g in groups)} without a check")
    return ("fail" if failing else "warn" if unverified else "pass"), "; ".join(parts)


def _plan_keys(fleet: FleetConfig, paths: Paths, declared: _Declared | None):
    """The key check's plan (`key_checks.plan_fleet`), which sends nothing, or
    None and why it could not be made."""
    from .key_checks import plan_fleet

    declared = declared if declared is not None else _read_declared(fleet, paths)
    if declared.read is None:
        return None, declared.why
    try:
        return plan_fleet(paths, fleet, declared=declared.read), ""
    except Exception as exc:  # noqa: BLE001 - a health command never crashes
        return None, f"the key check could not be planned ({type(exc).__name__})"


def _not_recorded(planned, run) -> str:
    """The plan's (bot, key) pairs the record has no answer for, as ``N not in
    this record: KEY (for bots)``, or "". The alert chat, which only a whole
    check asks about, is one of them, and no key."""
    from .key_checks import key_label

    by_key: dict[str, list[str]] = {}
    for bot, key in sorted(planned.pairs - {(r.bot, r.key) for r in run.results}):
        by_key.setdefault(key_label(key), []).append(bot)
    return _listed("not in this record", by_key) if by_key else ""


def _off_and_on(name: str, several: bool = False) -> str:
    """The documented way back for a job that is gone from the scheduler: an update installs one that is turned on."""
    off, on = "turn it off in fleet.yaml", "turn it on again"
    if name == "code-audit-sweep":
        off += " (`fleet.sweep.enabled: false`)"
    elif name.startswith("briefing-"):
        off, on = "take its slot out of the bot's `briefing` in fleet.yaml", "put it back"
    else:
        off += f" (`defaults.jobs.{'NAME' if several else name}.enroll: false`)"
    return f"{off}, `{APPLY_SETTINGS}`, {on}, `{APPLY_SETTINGS}`"


def _job_state(units: list, linux: bool) -> str:
    """How a timed job stands in the scheduler. `units` are its observed units: a service and its timer on Linux."""
    shown = [dict(unit.properties) for unit in units]
    masks = {item.get("UnitFileState") for item in shown if item.get("LoadState") == "masked"}
    if masks:
        return "masked" if masks == {"masked-runtime"} else "masked_for_good"
    if any(not unit.installed for unit in units):
        return "missing"
    if any(saved.content != unit.generated.content for unit in units for saved in unit.installed):
        return "differs"
    main = dict(next((unit for unit in units if unit.declaration.source.suffix == ".timer"), units[0]).properties)
    if linux:
        enabled = main.get("UnitFileState") in {"enabled", "enabled-runtime"}
        return "scheduled" if enabled and main.get("ActiveState") == "active" else "off"
    if main.get("EnabledState") == "disabled":
        return "off"
    return "unloaded" if main.get("LoadState") == "unloaded" else "scheduled"


def _job_line(state: str, names: list[str], observed: dict) -> str:
    """The warning for the jobs that stand like this, with the command for it."""
    if state in ("missing", "masked"):
        ways: dict[str, list[str]] = {}
        for name in names:
            ways.setdefault(_off_and_on(name, len(names) > 1), []).append(name)
        words = ("timed job(s) not scheduled: {0} — to get one back: {1}" if state == "missing"
                 else "timed job(s) paused by a runtime mask: {0} — to lift it: {1}")
        return "; ".join(words.format(", ".join(same), way) for way, same in ways.items())
    if state == "masked_for_good":
        return "timed job(s) masked on this computer: " + ", ".join(
            f"{name} (`systemctl --user unmask "
            f"{' '.join(sorted(unit.declaration.source.name for unit in observed[name]))}`, then {_off_and_on(name)})"
            for name in names)
    if state in ("off", "unloaded"):
        each = []
        for name in names:
            main = next((unit for unit in observed[name] if unit.declaration.source.suffix == ".timer"),
                        observed[name][0])
            if state == "unloaded":
                command = (f"`launchctl bootstrap {main.target.rsplit('/', 1)[0]} "
                           f"{shlex.quote(main.installed[0].path)}`")
            elif main.declaration.source.suffix == ".plist":
                command = f"`launchctl enable {main.target}`, from the next login"
            else:
                command = f"`systemctl --user enable --now {main.declaration.source.name}`"
            each.append(f"{name} ({command})")
        words = "switched off on this computer" if state == "off" else "installed and not loaded"
        return f"timed job(s) {words}: " + ", ".join(each)
    files = [f"{name} (`diff {shlex.quote(saved.path)} {shlex.quote(str(unit.declaration.source))}`)"
             for name in names for unit in observed[name] for saved in unit.installed
             if saved.content != unit.generated.content]  # "differs": the state that is left
    return ("timed job(s) whose installed file differs from the generated one, which an update with changes "
            f"refuses: {', '.join(files)} — a person decides which is right")


_NO_INSTALLED_BYTES = "loaded consumer lacks installed source bytes"  # the inventory's words for a file that is gone


def _way_out(units: list) -> str:
    """For a job whose file is gone while systemd still has it: what lets go of it, so that it reads as gone."""
    timers = sorted(unit.declaration.source.name for unit in units if unit.declaration.source.suffix == ".timer")
    failed = sorted(unit.declaration.source.name for unit in units
                    if dict(unit.properties).get("ActiveState") == "failed")
    steps = [f"`systemctl --user stop {' '.join(timers)}`"] if timers else []
    steps += [f"`systemctl --user reset-failed {' '.join(failed)}`"] if failed else []
    return ", ".join([*steps, "`systemctl --user daemon-reload`", "then run the doctor again"])


def _gone_before(record: dict) -> set[str]:
    """The unit files the unfinished update in ``record`` did not take away: gone or masked before it began.
    Its `intent` for such a unit carries the kept mask, or has no installed file and is not an addition."""
    consumers = record.get("consumers")
    gone = set()
    for item in consumers.values() if isinstance(consumers, dict) else ():
        intent = item.get("intent") if isinstance(item, dict) else None
        if not isinstance(intent, dict) or intent.get("kind") == "added":
            continue
        declaration = intent.get("declaration")
        source = declaration.get("source") if isinstance(declaration, dict) else None
        if isinstance(source, str) and (intent.get("preserved_mask") or not intent.get("installed")):
            gone.add(Path(source).name)
    return gone


_UPDATE_OPEN_S = 3600  # one hour, as long as the fleet digest reads a stretch that names an update as normal


def _began_stopping(record: dict) -> int | None:
    """When the unfinished update in ``record`` began to stop the bots, in epoch seconds, by the updater's
    own mark (`coverage.fenced`, which `host update history` reads too). None when that is not on record."""
    coverage = record.get("coverage")
    coverage = coverage if isinstance(coverage, dict) else {}
    fenced = coverage.get("fenced") if coverage.get("request_id") == record.get("request_id") else None
    at = fenced.get("at") if isinstance(fenced, dict) else None
    return at if type(at) is int else None


def check_update(paths: Paths, report: DoctorReport) -> None:
    """One line for an update that has not finished: information for an hour from when it began to stop the
    bots, then a warning. One that stopped half way keeps bots and jobs paused (#1003). Reads only."""
    if paths.package.installation is None:
        return
    from . import planned_restart

    record = planned_restart._running_update(paths.root)
    if not record:
        return
    status = "`claudlobby host update status`"
    began = _began_stopping(record)
    if began is None:
        if record.get("phase") == "prepare":
            report.add("update", "pass", f"an update has not begun to stop the bots: {status}")
        else:
            report.add("update", "warn", f"an update has not finished, since when is not on record: {status}")
        return
    when = datetime.fromtimestamp(began, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent = time.time() - began < _UPDATE_OPEN_S
    report.add("update", "pass" if recent else "warn",
               f"an update that began at {when} {'is under way' if recent else 'has not finished'}: {status}")


def check_jobs(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Every timed job of this team that should run and does not, each with the command for its case (#1003, #839).

    Judged on the settings that are applied: `manifest` says when fleet.yaml has changed since. Reads only.
    """
    if paths.package.installation is None:
        return
    import platform

    from . import active_config, failed_units, planned_restart, supervision_inventory
    from .config import _load_system_defaults
    from .config_units import unit_declaration

    prefix = f"{fleet.service_prefix}."
    try:
        snapshot = active_config.read_current_config(
            paths.root, installation=paths.package.installation, revision=paths.package.source_revision)
        placement = snapshot.get("supervision")
        manager = placement["manager"] if placement else platform.system()
        rows = [row for row in snapshot["units"] if row["platform"] == manager]
        jobs: dict[str, list[dict]] = {}
        for row in rows:
            unit = Path(row["source"]).name
            if (row["scope"] == "fleet" and row["fleet"] == fleet.name and not row["bot"]
                    and not supervision_inventory.is_unit_template(unit)):
                jobs.setdefault(Path(unit).stem.removeprefix(prefix), []).append(row)
        declarations = tuple(unit_declaration(row) for row in rows)
        shipped = set(_load_system_defaults()["defaults"]["jobs"])
    except Exception:  # noqa: BLE001 — a health command says what it cannot read and goes on
        report.add("jobs", "warn", "which timed jobs this team has, and whether they are scheduled, is not known: "
                                   "the applied settings cannot be read")
        return

    on = sorted(name for name, units in jobs.items() if any(row["enroll"] for row in units))
    off = ", ".join(sorted((shipped | set(jobs)) - set(on)))
    try:
        names = frozenset(Path(row["source"]).name for name in on for row in jobs[name])
        units, issues = (), ()
        if names:
            adapter = supervision_inventory.Adapter(paths.package)
            inventory = supervision_inventory.collect_enrollment(
                paths.root, declarations, package=paths.package, only_names=names,
                adapter=adapter.one_pass(adapter.read("svc_inventory_catalog")))  # the same reads, fewer processes
            if inventory.manager != manager:
                raise supervision_inventory.InventoryError("another service manager answered")
            units, issues = inventory.units, tuple(str(issue) for issue in inventory.issues)
    except Exception:  # noqa: BLE001
        report.add("jobs", "warn", f"whether {len(on)} timed job(s) are scheduled is not known: "
                                   "the scheduler cannot be read")
        if off:
            report.add("jobs", "pass", f"off in the settings: {off}")
        return

    failed: set[str] = set()
    failed_timers: set[str] = set()
    failures_unread = False
    try:
        listed = failed_units.read_failed_units(paths.root, adapter=supervision_inventory.Adapter(paths.package))
        for unit in listed["units"]:
            if (unit["scope"] == "fleet" and unit["fleet"] == fleet.name and unit["state"] == "failed"
                    and unit["template"] is None):
                stem = Path(unit["unit"]).stem if unit["surface"] == "systemd" else unit["unit"]
                failed.add(stem.removeprefix(prefix))
                if unit["surface"] == "systemd" and unit["unit"].endswith(".timer"):
                    failed_timers.add(stem.removeprefix(prefix))
    except Exception:  # noqa: BLE001
        failures_unread = bool(on)

    record = planned_restart._running_update(paths.root)
    updating = bool(record) and record.get("phase") != "prepare"  # before that it has stopped nothing
    gone_before = _gone_before(record) if updating else set()
    observed, found, reasons, scheduled = {}, {}, {}, 0
    for name in on:
        members = {Path(row["source"]).name for row in jobs[name]}
        observed[name] = [unit for unit in units if unit.declaration.source.name in members]
        refused = [issue.split(": ", 1)[1] for issue in issues if issue.split(": ", 1)[0] in members]
        state = (_job_state(observed[name], manager == "Linux")
                 if len(observed[name]) == len(members) else "unjudged")
        # An open update parks, masks, unloads and writes units itself: its doing until it ends, whatever
        # the inventory says of them meanwhile. A job that was gone or masked before it began is not its doing.
        paused = updating and state in {"masked", "unloaded", "differs", "missing"} and not members & gone_before
        # Else a job that looks gone or parked may be one that systemd still has, which an update refuses:
        # with an objection from the inventory it is not judged.
        if refused and not paused and state in {"scheduled", "missing", "masked"}:
            if state == "missing" and manager == "Linux" and _NO_INSTALLED_BYTES in refused:
                refused = [f"its file is gone while systemd still has it: {_way_out(observed[name])}"]
            state = "unjudged"
        if paused:
            found.setdefault("paused", []).append(name)
        elif state == "scheduled":
            scheduled += 1
        elif not (state == "off" and name in failed_timers):  # a failed timer is named by its failure
            found.setdefault(state, []).append(name)
            if state == "unjudged":
                reasons[name] = refused[0] if refused else "its generated file cannot be read"

    if failed & set(on):
        report.add("jobs", "warn", f"timed job(s) whose last run failed: {', '.join(sorted(failed & set(on)))} "
                                   "(`claudlobby host supervision failed`)")
    if failures_unread:
        report.add("jobs", "warn", "whether the last run of a timed job failed is not known")
    for state in ("missing", "off", "unloaded", "masked", "masked_for_good", "differs"):
        if state in found:
            report.add("jobs", "warn", _job_line(state, found[state], observed))
    if "unjudged" in found:
        report.add("jobs", "warn", "timed job(s) not judged: " + ", ".join(
            f"{name} ({reasons[name]})" for name in found["unjudged"]))
    # "0 scheduled" is no good news when some should run: then only what is off.
    good = [f"{scheduled} timed job(s) scheduled"] if scheduled or not on else []
    good += [f"off in the settings: {off}"] if off else []
    if good:
        report.add("jobs", "pass", "; ".join(good))
    if "paused" in found:
        report.add("jobs", "pass", f"paused for an update: {', '.join(found['paused'])} "
                                   "(`claudlobby host update status`)")


def check_credentials(fleet: FleetConfig, paths: Paths, report: DoctorReport, *,
                      live: bool = False, declared: _Declared | None = None) -> None:
    """The fleet's keys, as the one key check answers them (#3400, part 2c).

    By default this reads what the Plane has of the newest check, the hourly
    `creds-check` job's or a `host credentials check` run by hand, and of each
    key tested alone since, as `connector keys set` does; before the first
    check, of those keys only (`key_problems.last_run`). It contacts no
    provider. The rung shows those answers, grouped as the job groups them, and
    the time that none of them is older than. It also reads the check's plan,
    which sends nothing: a declared key the record has no answer for warns,
    naming it, however recent the record. With no record a fleet with no key to
    check passes and any other warns.

    With `live` it runs the key check now. It first prints the addresses it
    may contact to stderr, then tests only the keys the fleet's bots declare,
    never a value that is only in the operator's shell (#1377). Nothing is
    recorded and no one is told: `host credentials check` is the door that
    records.
    """
    from .key_problems import RecordUnusable, _when, group_results, last_run
    from .uptime import _fmt_duration

    if live:
        planned, why = _plan_keys(fleet, paths, declared)
        if planned is None:
            report.add("credentials", "warn", why)
            return
        hosts = planned.hosts
        print(f"host doctor --live: testing the keys fleet {fleet.name} declares; "
              + (f"contacting {', '.join(hosts)}" if hosts
                 else "no key has a check to run, so no provider is contacted"),
              file=sys.stderr, flush=True)
        try:
            found = planned.run()
        except Exception as exc:  # noqa: BLE001 - a health command never crashes
            report.add("credentials", "warn", f"the key check could not run ({type(exc).__name__})")
            return
        status, detail = _key_rung(group_results(found.results))
        report.add("credentials", status,
                   f"checked now, {found.requests} request(s) to {', '.join(hosts) or 'no provider'} "
                   f"in {found.seconds:.1f} s, not recorded: {detail}")
        return

    try:
        run, why = last_run(paths.root, fleet.name), ""
    except RecordUnusable as exc:
        run, why = None, f"the key check's record cannot be read ({exc})"
    except Exception as exc:  # noqa: BLE001 - a health command never crashes
        run, why = None, f"the key check's record cannot be read ({type(exc).__name__})"
    planned, unplanned = _plan_keys(fleet, paths, declared)
    if run is not None:
        status, detail = _key_rung(group_results(run.results))
        age = _fmt_duration(max(0.0, (datetime.now(timezone.utc) - run.at).total_seconds()))
        detail = f"recorded {_when(run.at)} ({age} ago): {detail}"
        gap = _not_recorded(planned, run) if planned is not None else (
            f"whether it covers the fleet's current keys cannot be told: {unplanned}")
        if gap:
            # A bot or key added since that run, no whole run yet, or the hourly
            # job off: the record cannot vouch for what it never asked (no time
            # threshold).
            status = "fail" if status == "fail" else "warn"
            detail += (f"; {gap}; `claudlobby --fleet {fleet.name} host doctor --live` checks now, "
                       "`host credentials check` checks and records")
        report.add("credentials", status, detail)
        return
    if planned is not None and planned.answers_nothing:
        report.add("credentials", "pass", "no bot of this fleet needs a key the key check answers, "
                                          "and the fleet names no alert chat")
        return
    why = why or "no key answer is recorded for this fleet: the hourly creds-check job records one"
    report.add("credentials", "warn",
               f"{why}; " + (f"{unplanned}; " if unplanned else "")
               + f"`claudlobby --fleet {fleet.name} host doctor --live` checks now")


# ----------------------------------------------------------------------
# Check: the Claudron door (CLI presence, capability probe, compat floor,
# session-loop evidence)
# ----------------------------------------------------------------------

#: A hook degradation older than this is history, not a live symptom.
_LOOP_DEGRADATION_WINDOW_DAYS = 7
#: Changes in the vault that no commit holds warn from here on. Until then somebody may still be writing.
_WAITING_CHANGES_AFTER_S = 24 * 3600


def _run(argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
    """Shared subprocess adapter, also used by the floor and git checks."""
    return _compat_run(argv, timeout=timeout)


def _claudron_doctor(vault: str, state: VaultMigrationState) -> list[tuple[str, str, str]]:
    """Render shared CLI state, retaining all of doctor's existing diagnostics."""
    name = "claudron-doctor"

    def of(code: str) -> list[str]:
        return [message for finding_code, message in state.findings if finding_code == code]

    others = sorted({code for code, _ in state.findings} - {"D001", "D007", "D008"})
    tail = (
        f"; {len(others)} other finding(s) ({', '.join(others)}): `claudron doctor --vault "
        f"{vault}` has the detail"
        if others else ""
    )
    fmt = f"vault format {state.vault_format}, engine format {state.engine_format}"
    if state.status == "unknown":
        rows = [(name, "warn", state.detail + tail)]
    elif state.status == "pending":
        shown = _shown([f"{ident} ({title})" for ident, title in state.pending], 4)
        count = len(state.pending) or len(of("D001"))
        rows = [(name, "warn", (
            f"{vault}: {fmt}: {count} migration(s) pending: {shown or 'see D001'} — a "
            f"human applies them with `claudron doctor --vault {vault} --fix`; claudlobby "
            f"never runs it{tail}"
        ))]
    elif state.status == "old_format":
        rows = [(name, "warn", f"{vault}: {fmt}, and nothing is pending{tail}")]
    else:
        rows = [(name, "pass", f"{vault}: {fmt}, no migration pending{tail}")]
    for code in ("D007", "D008"):
        rows.extend((f"{name}: {code}", "warn", f"{vault}: {message}") for message in of(code))
    return rows


def _floor_row_state(cap, cli_present: bool) -> tuple[str, str]:
    """Resolve one COMPAT_FLOOR row to (status, detail).

    Parked rows never probe and never read "unmet" — they are demand-gated by a
    recorded decision, not missing capability.
    """
    if cap.parked:
        return "pass", f"parked ({cap.parked}) — demand-gated, not built, not required"
    if cap.probe == PROBE_API:
        if vault_api_available():
            return "pass", f"met — {cap.requires}"
        return "warn", (
            f"unmet — {cap.requires}: install `claudlobby[vault]` "
            f"(the .claudron bridge parser is the degraded fallback)"
        )
    if cap.probe.startswith(PROBE_VERB_PREFIX):
        verb = cap.probe[len(PROBE_VERB_PREFIX) :]
        if not cli_present:
            return "warn", f"unmet — no claudron CLI on PATH (needs `{verb}`)"
        rc, _ = _run(["claudron", verb, "--help"], timeout=10.0)
        return (
            ("pass", f"met — `claudron {verb}` resolves")
            if rc == 0
            else ("warn", f"unmet — `claudron {verb}` not available (exit {rc})")
        )
    return "pass", (
        f"not probeable — {cap.requires} "
        f"(annotation: {cap.default_order_release})"
    )


def _why_uncounted(root: Path) -> tuple[str, bool]:
    """Why git has no count of unpushed commits here, and whether somebody has to act.

    Off its branch the vault has no upstream to count against, however well its
    pushes are configured. Each way back can lose commits that no branch holds,
    so the line first says how to keep them. A bot then reports it: the vault
    guard refuses it the rest.
    """
    git = ["git", "-C", str(root)]
    if _run([*git, "symbolic-ref", "-q", "HEAD"], 5.0)[0] != 1:
        return "no upstream — pushes are not configured", False
    git_dir = Path(_run([*git, "rev-parse", "--absolute-git-dir"], 5.0)[1].strip())
    at = shlex.join(git)
    if (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply" / "rebasing").is_file():
        return (f"a rebase is part-way (stopped, or still running) — `{at} branch NAME` keeps its commits."
                f" Then a bot reports it, and a person finishes it: `{at} status` says how,"
                " and an abort drops what is not committed"), True
    return (f"HEAD is detached, on no branch — `{at} branch NAME` keeps the commits that only it holds."
            f" Then a bot reports it, and a person goes back to a branch with `{at} switch BRANCH`"), True


def _last_sync(root: Path) -> tuple[str, bool]:
    """How the last try to sync this vault ended, and whether it reported a problem.

    `claudron sync` notes in `.claudron/sync.json` how a try ended: its time, `ok` or `refused`, and the time
    of the last `ok`. It notes `refused` whenever it had a problem to report, also when the notes went through,
    so the line says no more than that. A push that gets no answer in time leaves no note, and the one before
    it stands. `claudron sync --check` tells neither the last try nor the reason.

    The note is read only where it is a plain file, as `hooks.log` is.
    """
    from .uptime import _fmt_duration

    def ago(stamp: str) -> str:
        return _fmt_duration(max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()))

    note = root / ".claudron" / "sync.json"
    try:
        record = json.loads(note.read_text(encoding="utf-8")) if stat.S_ISREG(note.stat().st_mode) else {}
        state, tried = record["last_state"], ago(record["last_attempt_at"])
        worked = ago(record["last_ok_at"]) if "last_ok_at" in record else None
    except (FileNotFoundError, NotADirectoryError):
        return "no sync is on record here", False
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        state = None
    if state == "ok":
        return f"the last sync was recorded as ok {tried} ago", False
    if state != "refused":
        return "the record of the last sync cannot be read", False
    return (f"the last try to sync the notes reported a problem {tried} ago, "
            + (f"the last recorded as ok was {worked} ago" if worked else "and none is recorded as ok")), True


def _waiting_changes(git: dict) -> tuple[str, bool]:
    """What no commit holds yet, by the engine's count and its age of the oldest file, and whether that is too long.

    Without an age, as for a deleted note, the count stands alone. An answer in another form says nothing.
    """
    from .uptime import _fmt_duration

    count, age = git.get("uncommitted"), git.get("uncommitted_oldest_age_s", "")
    if type(count) is not int or count < 1 or not (age is None or type(age) is int) or not isinstance(git.get("state"), str):
        return "", False
    said = "1 change is in no commit" if count == 1 else f"{count} changes are in no commit"
    if age is None:
        return said, False
    if age < _WAITING_CHANGES_AFTER_S:
        return "", False
    return f"{said}, the {'file' if count == 1 else 'oldest file'} is dated {_fmt_duration(age)} ago", True


def _side_branch(root: Path, git: dict) -> str | None:
    """That the vault stands on another branch than the one it syncs on, where `claudron sync` refuses, and the way back.

    The engine takes the name of that branch from the remote, else from Git's settings on this computer. Those can
    name one that the vault does not have, so the way back is given only for a branch that is there, and a vault
    without a remote gets nothing: its notes are kept on one computer, on whichever branch.
    """
    branch, home = git.get("branch"), git.get("default_branch", 0)
    if git.get("state") != "side-branch" or not isinstance(branch, str) or not (home is None or isinstance(home, str)):
        return None
    at = ["git", "-C", str(root)]
    refs = set(_run([*at, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"], 5.0)[1].split())
    if not any(ref.startswith("refs/remotes/") for ref in refs):
        return None
    if home is None:
        return f"the vault is on branch `{branch}`, and which one it syncs on is not known, so `claudron sync` refuses"
    said = f"the vault is on branch `{branch}`, not on `{home}`, so `claudron sync` refuses"
    if refs.isdisjoint((f"refs/heads/{home}", f"refs/remotes/origin/{home}")):
        return said
    return (f"{said} — a person goes back with `{shlex.join([*at, 'switch', home])}`, unless a changed file is in the way"
            f" (what was committed on `{branch}` stays there)")


def _loop_evidence(vault: str, git: dict | None = None) -> tuple[str, str]:
    """Loop-execution evidence for one vault: is a wired loop actually running?

    Independent signals, none of which needs the network:

    * **the last sync** — what the engine noted of it (`_last_sync`). It comes
      first. A problem warns, with the command that tries again, where the
      branch has an upstream. Elsewhere `_why_uncounted` says why and sets the
      level: off its branch the way back, and without an upstream no warning,
      since notes kept on one computer have none.
    * **the engine's account of the repository** — `git`, from `claudron doctor`.
      Changes that no commit holds (`_waiting_changes`), and a vault left on a
      side branch (`_side_branch`). Without an answer the line says nothing of
      them; the engine's own row says why there is none.
    * **git** — SessionEnd pushes. Commits piling up unpushed is the silent
      push-loss symptom the program's risk table names; a stale HEAD is a loop
      that stopped capturing.
    * **hooks.log** — the engine only writes there when a hook *degrades*
      (fail-open by contract), so its absence proves nothing but its recent
      contents prove a lot.
    """
    root = Path(vault).expanduser()
    if not root.is_dir():
        return "warn", f"{vault}: not present on this host"

    bits: list[str] = []
    degraded = False

    rc, out = _run(["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"], 5.0)
    if rc != 0:
        bits.append("not a git repo — no sync evidence")
    else:
        last_sync, trouble = _last_sync(root)
        git = git or {}
        side = _side_branch(root, git)
        rc, out = _run(["git", "-C", str(root), "log", "-1", "--format=%cI"], 5.0)
        bits.append(
            f"last commit {out.strip()}"
            if rc == 0 and out.strip()
            else "no commits yet"
        )
        rc, out = _run(
            ["git", "-C", str(root), "rev-list", "--count", "@{upstream}..HEAD"], 5.0
        )
        if rc != 0:
            if side is None:
                why, degraded = _why_uncounted(root)
                bits.append(why)
        elif out.strip() not in ("0", ""):
            bits.append(f"{out.strip()} commit(s) unpushed")
            degraded = True
        else:
            bits.append("in sync with upstream")
        first = [last_sync]
        if side is not None:
            first.append(side)
            degraded = True
        elif rc == 0:
            waiting, too_long = _waiting_changes(git)
            sync = f" — `{shlex.join(['claudron', 'sync', '--vault', str(root)])}`"
            if trouble:
                first[0] += f"{sync} tries again, which commits and pushes, and names what is still wrong"
            elif too_long:
                # An open merge, for one, makes a sync refuse before it writes anything.
                waiting += sync + (" commits what it may, pushes, and names what a person commits with git"
                                   if git["state"] in ("dirty", "stale-lock") else " names what is in the way")
            if waiting:
                first.append(waiting)
            degraded = degraded or trouble or too_long
        bits[:0] = first

    log_path = root / ".claudron" / "hooks.log"
    if not log_path.is_file():
        bits.append("no hook degradation logged")
    else:
        try:
            last = [ln for ln in log_path.read_text().splitlines() if ln.strip()][-1]
        except (OSError, IndexError):
            last = ""
        if not last:
            bits.append("no hook degradation logged")
        else:
            bits.append(f"last hook degradation: {last[:160]}")
            stamp = last.split(" ", 1)[0]
            try:
                age = datetime.now() - datetime.fromisoformat(stamp)
                if age <= timedelta(days=_LOOP_DEGRADATION_WINDOW_DAYS):
                    degraded = True
            except ValueError:
                degraded = True  # unparseable stamp — surface it rather than hide it

    return ("warn" if degraded else "pass"), f"{vault}: " + "; ".join(bits)


def check_claudron(
    fleet: FleetConfig, paths: Paths, report: DoctorReport, *,
    migration_reader: MigrationReader | None = None,
) -> None:
    """The claudron door check ``claudron_compat``'s docstring promises.

    Silent for a fleet with no vault-wired bot — nothing to diagnose. For a
    vault-wired fleet it reports, in order: CLI presence, the engine capability
    probe, every COMPAT_FLOOR row as met/unmet/parked, per-vault
    loop-execution evidence so a wired-but-dead session loop is visible in
    steady state, and, for each vault this host holds, what `claudron doctor`
    says only a human should act on (`_claudron_doctor`; never `--fix`).

    Warn-level throughout, deliberately: a host can be composing for a fleet it
    does not itself run, and a diagnostic that fails the whole doctor run on
    that basis would be asserting more than the contract does.
    """
    wired = {
        bot_id: bot.claudron_vault_path
        for bot_id, bot in fleet.bots.items()
        if bot.claudron_vault_path
    }
    if not wired:
        return

    cli_present = shutil.which("claudron") is not None
    if migration_reader is None:
        migration_reader = vault_migration_reader(run=_run, timeout=CLAUDRON_DOCTOR_TIMEOUT_S)
    if cli_present:
        report.add("claudron-cli", "pass", f"{len(wired)} vault-wired bot(s)")
        first_vault = sorted(set(wired.values()))[0]
        if Path(first_vault).expanduser().is_dir():
            state = migration_reader(first_vault)
            status, detail = state.probe_status, state.probe_detail
        else:
            # Preserve the engine row without asking doctor about a vault this
            # host does not hold; the loop row owns that absence.
            status, detail, _ = _claudron_probe(
                first_vault, run=_run, timeout=min(10.0, CLAUDRON_DOCTOR_TIMEOUT_S)
            )
        report.add("claudron-engine", status, detail)
    else:
        report.add(
            "claudron-cli",
            "warn",
            f"{len(wired)} vault-wired bot(s) but no claudron on PATH — bots reach "
            f"the vault through the CLI (see {CLAUDRON_INTEGRATION_URL})",
        )

    for cap in COMPAT_FLOOR:
        status, detail = _floor_row_state(cap, cli_present)
        report.add(f"claudron-floor: {cap.feature}", status, detail)

    for vault in sorted(set(wired.values())):
        # A vault this host does not hold is the loop row's to report; the
        # engine is only asked about one it can reach.
        state = migration_reader(vault) if cli_present and Path(vault).expanduser().is_dir() else None
        status, detail = _loop_evidence(vault, state.git if state else None)
        report.add("claudron-loop", status, detail)
        if state:
            for row in _claudron_doctor(vault, state):
                report.add(*row)


def check_vault_key_files(fleet: FleetConfig, report: DoctorReport) -> None:
    """Key and credential file names in the repository of a vault that the fleet's bots are wired to (#1968)."""
    from . import vault_key_files

    wired = {bot.claudron_vault_path for bot in fleet.bots.values() if bot.claudron_vault_path}
    held = sorted(str(path) for path in {Path(vault).expanduser() for vault in wired} if path.is_dir())

    def engine(vault: str):
        if shutil.which("claudron") is None:
            return None
        _, _, data = _claudron_probe(vault, run=_run, timeout=10.0)
        return (data or {}).get("engine_version")

    for row in vault_key_files.rows(held, engine):
        report.add("vault key files", *row)


# ----------------------------------------------------------------------
# Check: a residual pre-cutover workstream file the plane does not hold (#1635)
# ----------------------------------------------------------------------


def check_workstream_residual(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """A registry file with rows while the plane holds none is the "two
    stores, one reader" state the F18 closure existed to end. The plane's
    empty answer for this fleet's workstreams is LEGITIMATE on its own --
    nothing downstream can raise it from inside that read -- only a
    comparison against the file can. Outlives the importer
    (`claudlobby migration workstreams`): once every fleet is imported
    this rung goes quiet, and it is what catches the NEXT stranded file
    from the next store that moves without its data.

    Silent (no check added) for a fleet with no residual file at all -- the
    common, healthy, post-import case -- matching `check_claudron`'s own
    "nothing to diagnose" convention. UNLIKE the absent case, a file that
    EXISTS but could not be read or parsed is `warn`, never silent: an
    unreadable residual is not the same fact as no residual, and collapsing
    the two is exactly the unreachable-vs-empty confusion `source_state.py`
    exists to prevent one layer over."""
    from .source_state import SOURCE_OK, SOURCE_UNREADABLE, probe_source
    from .workstreams import plane_workstreams

    resid = paths.fleet_state / "workstreams.json"          # the writer's old home
    probe = probe_source(resid)
    if probe.state != SOURCE_OK:
        if probe.state == SOURCE_UNREADABLE:
            report.add(
                "workstream registry",
                "warn",
                f"{resid.name} exists but could not be opened -- cannot tell"
                " whether it holds rows the plane lacks",
            )
        return                                               # SOURCE_ABSENT: nothing to diagnose

    try:
        file_doc = json.loads(resid.read_text())
        file_ids = set((file_doc.get("workstreams") or {}))
    except (OSError, ValueError) as exc:
        report.add(
            "workstream registry",
            "warn",
            f"{resid.name} is present but not readable as the registry's JSON: {exc}",
        )
        return

    entries, note = plane_workstreams(paths)
    if entries is None:
        report.add(
            "workstream registry",
            "warn",
            f"{resid.name} is present but the plane could not be read ({note})"
            " -- cannot tell a residual from an imported row",
        )
        return

    missing = sorted(file_ids - set(entries))
    if missing:
        report.add(
            "workstream registry",
            "fail",
            f"{len(missing)} row(s) in {resid.name} the plane does not hold"
            f" ({_shown(missing, 3)})"
            f" -- run `claudlobby --fleet {fleet.name} migration workstreams --apply`",
        )
    else:
        report.add(
            "workstream registry",
            "pass",
            f"{resid.name} holds {len(file_ids)} row(s), all present on the plane"
            " -- safe to --archive if this file is still here",
        )


# ----------------------------------------------------------------------
# Check: fleet.yaml validates
# ----------------------------------------------------------------------


def check_session_export(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Read the same per-bot progress files granted to the monitor's jq door."""
    from .source_state import SOURCE_OK, SOURCE_UNREADABLE, probe_source
    from .session_export import STALL_AFTER, _instant
    from datetime import timezone
    now = datetime.now(timezone.utc)
    for bot in fleet.bots:
        path = paths.fleet_state / "session-export" / f"{bot}.json"
        probe = probe_source(path)
        if probe.state != SOURCE_OK:
            if probe.state == SOURCE_UNREADABLE:
                report.add("session-export", "warn", f"{path} exists but cannot be read")
            continue
        try:
            state = json.loads(path.read_text())
            if not isinstance(state, dict):
                raise ValueError("state must be an object")
            failures, pending = state.get("consecutive_failures", 0), state.get("pending", 0)
            if type(failures) is not int or type(pending) is not int:
                raise ValueError("invalid failure or pending count")
            if failures >= STALL_AFTER:
                report.add("session-export-stalled", "warn", f"{bot}: {state.get('last_failure')} ({path})")
            last_ack = _instant(state.get("last_ack_at"), datetime.min.replace(tzinfo=timezone.utc))
            if pending > 0 and (now - last_ack).total_seconds() > 86400:
                report.add("session-export-cursor-age", "warn", f"{bot}: {pending} pending; last ack {state.get('last_ack_at')} ({path})")
            if state.get("last_skip"):
                report.add("session-export", "pass", f"{bot}: skipped: {state['last_skip']} ({path})")
        except (OSError, ValueError, TypeError) as exc:
            report.add("session-export", "warn", f"{path}: invalid or unreadable JSON: {exc}")


def check_switches(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """The `switches` rung — every knob the system ships, and its state here.

    This rung exists because of what the defaults flip does NOT change: four
    doors still ship off, and a door that ships off with no surface is
    indistinguishable from a door that does not exist. The ruling that put
    everything else on is the same ruling that says what stays off must be
    NAMED where the operator looks, with the one line that arms it — so this
    is not a nice-to-have beside the flip, it is the other half of it.

    Never a FAILURE, and never a warning either. A fleet that turned the
    re-check off did so on purpose; flagging it would train operators to
    ignore the rung, which is how the surface stops working. It reports.
    """
    from . import switches as _sw

    try:
        rows = _sw.resolve(paths, fleet)
    except Exception as exc:  # noqa: BLE001 — a health command never crashes
        report.add("switches", "warn", f"could not resolve: {exc}")
        return
    report.switch_rows = rows
    report.add("switches", "pass", _sw.summary_line(rows))


def check_ignition(
    fleet: FleetConfig,
    paths: Paths,
    report: DoctorReport,
    doors: list | None = None,
) -> None:
    """The composite question #1633 exists for: does ANYTHING give an idle
    bot on this fleet a turn?

    Five doors can start a bot's own turn, and a reviewed 21-bot host had
    four of five unarmed with no surface saying so — an operator reading
    `task-recheck: on` and a validator warning buried in a count concluded
    the beat ran. This rung answers the composite question directly.

    Reads DECLARED state only (:func:`ignition.ignition_doors`) — whether an
    armed door is actually ENROLLED is composed-vs-enrolled drift, #839/#1040's
    door, not this one's; the detail line says so rather than silently
    claiming a narrower guarantee than "armed" sounds like.

    Never a failure, and a WARN only when idle turns are actually in play —
    see :func:`ignition.ignition_gap` for why a manager-less fleet PASSes on
    that fact alone, and `TestIgnitionGapIsTheRungsOwnPredicate` for the pin
    that keeps this ladder and that predicate answering alike.

    ``doors`` is passed by :func:`run_doctor`, which resolves them once for
    every rung that asks — see :func:`ignition.ignition_gap`.
    """
    from .ignition import ignition_doors, ignition_warning_tail

    doors = ignition_doors(fleet, paths) if doors is None else doors
    armed = [d for d in doors if d.armed]
    if armed:
        report.add(
            "ignition",
            "pass",
            f"{len(armed)}/{len(doors)} door(s) armed (declared state): "
            + ", ".join(d.name for d in armed),
        )
        return
    if not fleet.leaf_manager_bots():
        report.add(
            "ignition",
            "pass",
            "no leaf manager on this fleet — no idle-turn beat applies",
        )
        return
    cheapest = next(d for d in doors if d.name == "briefing.slots")
    report.add(
        "ignition",
        "warn",
        f"0/{len(doors)} door(s) armed — nothing gives an idle bot a turn "
        "(declared state; an armed-but-unenrolled door reads differently — "
        "see #839/#1040)."
        # A leaf manager exists on this path, and doctor's goal-binding rung
        # warns for ANY leaf manager with no projects (its own plain line
        # covers the bot the check-in is not composed onto), so `not
        # fleet.projects` is exactly that rung's condition here. `validate`
        # has no such line and so asks a narrower question — #1680.
        + ignition_warning_tail(
            cheapest.arm_line, goal_binding_warns=not fleet.projects
        ),
    )


def check_delivery(
    fleet: FleetConfig, paths: Paths, report: DoctorReport, *,
    run: bool = True,
) -> None:
    """Is finished work actually DELIVERED? (#1745)

    Two states where work is 100% done and 0% delivered: a branch ahead of the
    default branch with no PR, and an open PR whose head is BEHIND its own
    branch ref. Neither covers the other. The live instances are in #1745 and
    #1746 respectively.

    WARN, never fail. Like `check_claudron` and `check_manifest_provenance` this
    reports on repositories claudlobby does not own, and "a branch with no PR"
    is not automatically wrong — only a human can tell stranded delivery from
    work legitimately in flight, which is why the rung reports and stops.

    IT STATES ITS BOUNDS WHATEVER THE VERDICT, including when it is clean:
    silence that could mean "nothing undelivered" or could mean "did not look"
    is the class this rung exists to close, and reproducing it here would be the
    defect one level up. When it is not run at all, it says THAT rather than
    saying nothing.
    """
    from .delivery import DEFAULT_BUDGET_S, check_repo

    if not run:
        report.add("delivery", "skip",
                   "not run (--no-delivery): undelivered work is UNCHECKED, "
                   "not clean — re-run without the flag")
        return

    repos: dict[str, str] = {}
    for bot in fleet.bots.values():
        sc = getattr(bot, "scope", None)
        for repo in (getattr(sc, "repos", None) or []):
            qualified = repo if "/" in repo else (
                f"{sc.org}/{repo}" if getattr(sc, "org", None) else repo)
            if "/" not in qualified:
                continue
            # A local checkout makes the branch half local-only; without one the
            # rung still runs its PR half and says the other did not run.
            name = qualified.split("/", 1)[1]
            found = ""
            for bot_name in fleet.bots:
                cand = paths.runtime_bots / bot_name / "projects" / name
                if (cand / ".git").exists():
                    found = str(cand)
                    break
            repos.setdefault(qualified, found)

    if not repos:
        report.add("delivery", "pass",
                   "no repos in any bot's scope — nothing to reconcile")
        return

    # ONE deadline for the whole run, not one per repo (#1745 review). A
    # per-repo budget has no run-wide ceiling -- it is budget x repos, so what a
    # human waits through grew with fleet size, and that ceiling is what gets
    # `--no-delivery` aliased permanently.
    import time as _time
    run_deadline = _time.monotonic() + DEFAULT_BUDGET_S

    findings: list[str] = []
    bounds: list[str] = []
    full = partial = unreached = 0
    not_clean: list[str] = []
    for repo, checkout in sorted(repos.items()):
        f = check_repo(repo, checkout, deadline=run_deadline)
        for b in f.no_pr:
            findings.append(f"{repo} {b}: ahead of default, NO PR — committed and "
                            "pushed, invisible to every read door")
        for line in f.stale_pr_head:
            findings.append(f"{repo} {line}")
        bounds.append(f"{repo}: {f.bound_line()}")
        # THE RUNG CONSULTS `clean` -- it is the stated invariant, so it has to
        # be the thing that decides, not a property only tests mention. An
        # invariant nothing reads is decoration, and a correct one nothing reads
        # protects exactly as much as a wrong one (review).
        if not f.clean:
            not_clean.append(repo)
        if not f.checked:
            unreached += 1
        elif not f.complete:
            partial += 1
        else:
            full += 1

    # Run-wide, the budget can stop PART-WAY THROUGH a repo, which a per-repo
    # clock could not do -- so coverage is stated as three counts rather than
    # left to be inferred from the per-repo bounds. Leading with it matters when
    # it is short: "nothing undelivered" over two of four repos is a different
    # claim from the same words over all four.
    coverage = f"{full}/{len(repos)} repo(s) fully checked"
    if partial:
        coverage += f", {partial} partially"
    if unreached:
        coverage += f", {unreached} NOT REACHED (run budget spent)"
    detail = coverage + " — " + "; ".join(bounds)
    if findings:
        report.add("delivery", "warn",
                   f"{len(findings)} undelivered: {_shown(findings, 4, ' | ')} — bounds: {detail}")
    elif not_clean:
        # NO FINDINGS IS NOT A PASS WHEN COVERAGE WAS SHORT. An earlier version
        # reported `pass` here on the reasoning that "no findings is still a
        # pass; the bound is what changed" -- and a test pinned that as correct,
        # so the suite went green certifying that a repo nobody looked at may be
        # reported healthy. A health check that did not finish looking has not
        # produced a clean answer; it has produced no answer, and the two must
        # not share a status.
        report.add("delivery", "warn",
                   f"nothing undelivered IN WHAT WAS CHECKED, but "
                   f"{len(not_clean)} repo(s) were not fully checked "
                   f"({_shown(sorted(not_clean), 3)}) — this is not a clean answer for those"
                   f" — bounds: {detail}")
    else:
        report.add("delivery", "pass", f"nothing undelivered — bounds: {detail}")


def check_manifest_provenance(
    fleet: FleetConfig, paths: Paths, report: DoctorReport
) -> None:
    """Did the fleet's manifest move under the running fleet? (#1722)

    `diff` answers "what would generate change now"; nothing answered "did my
    INPUTS change since the runtime was built". In the outage this comes from, a
    stopped rebase checked out another branch's tree, the manifest reverted on
    disk, the next generate composed from the reverted file, and every surface
    read healthy.

    WARN, never fail, for the same reason `check_claudron` is warn-level: this
    rung reports the state of a sibling checkout that claudlobby does not own.
    """
    from .composer import (
        MANIFEST_PROVENANCE_SCHEMA,
        changed_manifest_inputs,
        manifest_change_attribution,
        manifest_warnings,
        read_manifest_provenance,
    )

    # SILENT on a fleet that was never composed, the way check_claudron is
    # silent for a fleet with no vault-wired bot: there is no runtime whose
    # inputs could have moved, and "regenerate to record what this runtime was
    # composed from" is nonsense addressed to a runtime that does not exist.
    # doctor already has rungs for a fleet with no activated runtime yet.
    if not paths.runtime_bots.is_dir() or not any(paths.runtime_bots.iterdir()):
        return

    prov = read_manifest_provenance(paths)
    if prov is None:
        report.add("manifest-provenance", "warn",
                   f"composed by a claudlobby without provenance — apply the configuration with `{APPLY_SETTINGS}` to record its source")
        return
    if prov.get("schema") != MANIFEST_PROVENANCE_SCHEMA:
        report.add("manifest-provenance", "warn",
                   f"provenance schema {prov.get('schema')!r} is not the "
                   f"{MANIFEST_PROVENANCE_SCHEMA} this build reads — not "
                   f"interpreting it; apply the configuration with `{APPLY_SETTINGS}` to record it again")
        return

    changed = changed_manifest_inputs(fleet, paths, prov)
    if changed:
        # HOW it changed, asked of the tree NOW — the compose-time record is a
        # snapshot and cannot answer this once the git state has been repaired.
        how = manifest_change_attribution(fleet, paths)
        try:
            added = _never_added(fleet, paths) if "fleet.yaml" in changed else []
        except Exception:  # noqa: BLE001 — the service check says that fleet.yaml cannot be read
            added = []
        remedy = (_never_added_remedy(fleet, added) if added else
                  f"apply it with `{APPLY_SETTINGS}`; a bot reads bot.conf and CLAUDE.md at session start, so a running bot takes the change at its next restart")
        report.add("manifest-provenance", "warn",
                   f"manifest changed since the running fleet was composed "
                   f"({', '.join(changed)}; composed {prov.get('composed_at')})"
                   + (f"; {how}" if how else "") + f" — {remedy}")
        return

    # Compose-time conditions are reported even when nothing has changed since:
    # a fleet composed FROM a wedged checkout is not made sound by the manifest
    # sitting still afterwards.
    for warning in manifest_warnings(prov):
        report.add("manifest-provenance", "warn", f"at compose time: {warning}")
        return

    report.add("manifest-provenance", "pass",
               f"inputs unchanged since compose ({prov.get('composed_at')})")


def check_fleet_validation(
    fleet: FleetConfig, paths: Paths, report: DoctorReport, *,
    migration_reader: MigrationReader | None = None,
) -> None:
    """Run the standard fleet validator and surface errors/warnings."""
    val_report = validate(fleet, paths, migration_reader=migration_reader)
    if val_report.has_errors:
        report.add(
            "fleet-yaml",
            "fail",
            f"{len(val_report.errors)} error(s): {val_report.errors[0][:100]}",
        )
    elif val_report.warnings:
        # Named by category, never a bare count: a new KIND of warning landing
        # inside an unchanged total is exactly what a count cannot show (#1663).
        report.add(
            "fleet-yaml",
            "warn",
            f"{warning_summary(val_report)} — `claudlobby config validate` prints each",
        )
    else:
        report.add("fleet-yaml", "pass", "fleet.yaml valid")


def check_goal_binding(
    fleet: FleetConfig,
    paths: Paths,
    report: DoctorReport,
    doors: list | None = None,
) -> None:
    """Whether this fleet is bound to a goal it can actually dispatch against.

    Its own named rung rather than part of `fleet-yaml`'s `N warning(s)`:
    these three findings each stop the check-in beat from producing work, and
    a count is not a thing an operator can act on. Calls the validator's
    helper — one definition, so the two surfaces cannot drift.
    """
    from .ignition import NO_DOOR_CO_REQUISITE, ignition_gap
    from .validator import ValidationReport, _validate_goal_binding

    sub = ValidationReport()
    _validate_goal_binding(fleet, paths, sub, doors=doors)
    if sub.warnings:
        report.add(
            "goal-binding",
            "warn",
            "; ".join(sub.warnings),
        )
        return

    if not fleet.projects:
        # The applicability gate adopted from `check_ignition` (#1680) —
        # rationale beside the conjunct itself, in `ignition.ignition_gap`.
        # Without it the two rungs printed a WARN and a PASS about one
        # question, each internally consistent, which is how it survived.
        if not fleet.leaf_manager_bots():
            report.add(
                "goal-binding",
                "pass",
                "no leaf manager on this fleet — nothing dispatches, so no "
                "project registry applies",
            )
            return
        detail = (
            "no projects: neither a projects.yaml nor any bot's scope.repos "
            "or project mount — "
            "nothing to dispatch against"
        )
        if ignition_gap(fleet, paths, doors):
            detail += NO_DOOR_CO_REQUISITE
        report.add("goal-binding", "warn", detail)
        return

    source = ("derived from " + " and ".join(derived_project_sources(fleet.projects))
              if fleet.projects_derived else declared_project_source(fleet.projects))
    report.add(
        "goal-binding",
        "pass",
        f"{len(fleet.projects)} project(s) ({source})"
        + ("; fleet mission declared" if fleet.mission else "; no fleet.mission"),
    )


# ----------------------------------------------------------------------
# Orchestrator
# ----------------------------------------------------------------------


def check_job_runs(fleet: FleetConfig, paths: Paths, report: DoctorReport) -> None:
    """Whether the computer's and this team's daily and weekly jobs ran when they were planned (#1597)."""
    if paths.package.installation is None:
        return
    from . import job_runs

    try:
        line = job_runs.summary(job_runs.survey(paths.root, paths.package, fleet.name))
    except Exception:  # noqa: BLE001 — a health command says what it cannot read and goes on
        line = ("warn", "whether timed jobs were missed is not known: the applied settings cannot be read")
    if line:
        report.add("job runs", *line)


def run_doctor(fleet: FleetConfig, paths: Paths, *,
               delivery: bool = True, live: bool = False, claude=None) -> DoctorReport:
    """Run all doctor checks and return the report. Only ``live`` lets the
    `credentials` rung contact a provider (`check_credentials`). ``claude`` is
    the run's `claude_doctor.ClaudeCode`; without one, nothing about Claude
    Code is checked and no program is started for it."""
    report = DoctorReport()
    # Resolved ONCE for the three rungs that ask the same question (#1680):
    # ignition_doors goes through the switch cascade, which shells out to
    # claudlobby/_runtime_scripts/env-tiers.sh. Falling back to None rather than guarding here keeps
    # the HOIST itself from becoming a new failure point — where a resolver
    # failure surfaces is then whatever it is on main. Deliberately not a
    # claim about WHICH rung that is: on a fleet with a leaf manager
    # `check_fleet_validation` runs first and re-resolves inside validate(),
    # so it would land there rather than at `check_ignition`.
    try:
        from .ignition import ignition_doors

        doors = ignition_doors(fleet, paths)
    except Exception:  # noqa: BLE001 — a health command never crashes early
        doors = None
    migration_reader = vault_migration_reader(run=_run, timeout=CLAUDRON_DOCTOR_TIMEOUT_S)
    check_fleet_validation(fleet, paths, report, migration_reader=migration_reader)
    check_manifest_provenance(fleet, paths, report)
    check_delivery(fleet, paths, report, run=delivery)
    check_goal_binding(fleet, paths, report, doors=doors)
    check_switches(fleet, paths, report)
    check_session_export(fleet, paths, report)
    check_ignition(fleet, paths, report, doors=doors)
    # Each bot's declarations and levels, read once for both rungs that need them.
    declared = _read_declared(fleet, paths)
    check_env_vars(fleet, paths, report, declared)
    check_env_modes(fleet, paths, report)
    check_jq(paths, report)
    check_mcp_configs(fleet, paths, report)
    check_mcp_packages(fleet, paths, report)
    check_npx_cache(paths, report)
    check_mcp_launch(fleet, paths, report)
    check_services(fleet, paths, report)
    check_update(paths, report)
    check_jobs(fleet, paths, report)
    check_job_runs(fleet, paths, report)
    check_credentials(fleet, paths, report, live=live, declared=declared)
    check_claudron(fleet, paths, report, migration_reader=migration_reader)
    check_vault_key_files(fleet, report)
    check_workstream_residual(fleet, paths, report)
    if claude is not None:
        claude.check_fleet(fleet, report, paths)
    return report


def format_report(report: DoctorReport) -> str:
    """Format the doctor report for terminal output."""
    lines = ["", "=== claudlobby host doctor ===", ""]
    for check in report.checks:
        if check.status == "pass":
            icon = "PASS"
        elif check.status == "warn":
            icon = "WARN"
        elif check.status == "skip":
            # A rung an operator deliberately turned off is not a failure, and
            # rendering it as one (the `else` below) trains people to ignore
            # FAIL. It is also not a WARN: a routine `--no-delivery` run would
            # then always warn, which trains the same thing one level down. SKIP
            # is its own word, counted separately, and the rung's own detail says
            # what is consequently unchecked (#1745).
            icon = "SKIP"
        else:
            icon = "FAIL"
        detail = f" — {check.detail}" if check.detail else ""
        lines.append(f"  [{icon}] {check.name}{detail}")
    lines.append("")
    p, w, f = len(report.passed), len(report.warnings), len(report.failures)
    sk = len([c for c in report.checks if c.status == "skip"])
    lines.append(f"  {p} passed, {w} warnings, {f} failures"
                 + (f", {sk} skipped" if sk else ""))
    lines.append("")
    if report.switch_rows:
        from . import switches as _sw
        lines.append(_sw.format_table(report.switch_rows))
    return "\n".join(lines)
