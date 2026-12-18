"""Build a private local Git runtime from the executing package, offline."""
from __future__ import annotations

from dataclasses import replace
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import venv

from .canary_agent import AGED_READ_CASES, HOST_PLACEHOLDER, TIER_LABELS, agent_pipes
from .installation import Installation, install_launcher, write_installation
from .resources import get_resources

BOTS = ("manager", "worker")
FLEET = "canary"
LEGACY = "legacy"
PAIRED = "paired"
OUTAGE = "outage"


def install_fixture(installation: Installation, resources, package: Path, lock: Path, *, empty_mcp=False):
    """Create a history-free fixture commit. Never clone a caller's checkout."""
    source = installation.source
    source.mkdir(parents=True)
    ignored = shutil.ignore_patterns("__pycache__", "_resources", "_artifact.json")

    def exclude(directory, names):
        # A reload preflights the entire library even with no MCPs selected.
        # Provide an empty catalog so the offline checks never warm packages.
        if empty_mcp and Path(directory) == resources.library / "mcp":
            return names
        return ignored(directory, names)

    for name, path in (("claudlobby", package), ("library", resources.library),
                       ("templates", resources.templates)):
        shutil.copytree(path, source / name, ignore=exclude)
    if empty_mcp and any((source / "library/mcp").iterdir()):
        raise ValueError("reload fixture needs an empty MCP catalog")
    for name in ("fleet.yaml.seed", "projects.yaml.seed", ".env.seed.example"):
        shutil.copy2(resources.seeds / name, source / name)
    if lock.is_file():
        shutil.copy2(lock, source / "requirements-runtime.lock")
    subprocess.run(["git", "init", "--quiet", str(source)], check=True)
    venv.EnvBuilder(with_pip=False, symlinks=True).create(installation.environment)
    sites, = installation.environment.glob("lib/python*/site-packages")
    # A failed teardown can outlive the export that created the fixture.
    # Copy only the installed core dependencies, never a caller's .pth
    # files, editable checkout, credentials or optional provider plugins.
    for name in ("yaml", "jinja2", "markupsafe", "pydantic", "pydantic_core",
                 "annotated_types", "typing_extensions", "typing_inspection"):
        spec = find_spec(name)
        if spec is None and name == "typing_inspection":
            continue  # older supported Pydantic versions do not require it
        if spec is None or not spec.origin:
            raise ValueError(f"missing canary dependency: {name}")
        module = Path(spec.origin)
        if spec.submodule_search_locations is None:
            shutil.copy2(module, sites / module.name)
        else:
            shutil.copytree(module.parent, sites / name, ignore=shutil.ignore_patterns("__pycache__"))
    write_installation(installation)
    # Resolve the new venv's host interpreter even if the caller's venv
    # used a local copy of Python inside the disposable export.
    install_launcher(installation, interpreter=(installation.environment / "bin/python").resolve())


def _commit(directory):
    git = ["git", "-C", str(directory)]
    subprocess.run([*git, "add", "--all"], check=True)
    if subprocess.run([*git, "diff", "--cached", "--quiet"]).returncode:
        subprocess.run([*git, "-c", "user.name=Example", "-c", "user.email=example@example.invalid",
                        "commit", "--quiet", "-m", "Private harness source"], check=True)


def _projects(directory):
    """Private worker checkouts for the pulse report. No remote or operator input."""
    for name in ("clean", "mixed", "untracked", "capped"):
        repo = directory / name
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet", "--template=", str(repo)], check=True)
        (repo / "tracked.md").write_text("Original\n")
        _commit(repo)

    (directory / "mixed/tracked.md").write_text("Edited\n")
    for path in ("mixed/.venv/pyvenv.cfg", "untracked/node_modules/x.js"):
        (directory / path).parent.mkdir()
        (directory / path).write_text("Fixture\n")
    for i in range(11):
        (directory / "capped" / f"draft-{i:02}.md").write_text("Draft\n")


def _manifest(base, prefix, *, fleet_name=FLEET, worker_activity=None):
    env = {"CLAUDE_BIN": str(base / "claude"), "OBSERVABILITY_PANE_STUCK_THRESHOLD": "1",
           "CANARY_WORKER_ACTIVITY": worker_activity or "", "CANARY_MANAGER_DIALOG": "0"}
    if worker_activity in ("turn", "limited") or worker_activity in AGED_READ_CASES:
        env["OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD"] = "1"
    if worker_activity in AGED_READ_CASES:
        env.update(KEEPALIVE_ACTIVE_WINDOW_S="1", OBSERVABILITY_INPUT_HELD_THRESHOLD="1")

    return {"fleet": {
        "name": fleet_name, "manager": "manager", "service_prefix": prefix,
        # Use the shipped event hooks for baseline measurements. All
        # unrelated system defaults and channels remain off.
        "system_defaults": {"hooks": True, "timers": True, "observability": False,
                            "guardrails": False, "protocols": False, "skills": False, "resources": False},
        "plugins": {"include_defaults": False},
        "accounts": {name: str(base / "home" / name) for name in BOTS},
        "defaults": {"channels": [], "mcp": [], "model": "sonnet",
                     "external_paths": [{"path": str(base / "claude"), "purpose": "Offline fixture agent"}]},
        "bots": {name: {"account": name, "expertise": [expertise],
                        "env": dict(env),
                        **role}
                 for name, expertise, role in (
                     ("manager", "orchestration", {"manages": ["worker"]}),
                     ("worker", "software-engineering", {"reports_to": "manager"}))}
    }}


def _pulse_roster(paths, prefix, base, *, name, missing_units):
    """A pulse-only roster in the old layout observes the same two private sessions (#611, #831).

    The compositor always binds each managed socket to its service name.
    Supply the old layout as fixture input before publication. Only
    bots in missing_units name services. No unit, timer or provider starts here.
    """
    import yaml

    roster = replace(paths, fleet_dir=paths.root / "local" / name)
    roster_prefix = prefix + name
    config = _manifest(base, roster_prefix, fleet_name=name)
    # Only the enrolled worker can lose and recover a session. Its peer
    # exists solely in the observation roster and never runs.
    bots = config["fleet"]["bots"]
    bots["manager"]["manages"].append("absent")
    bots["absent"] = dict(bots["worker"], account="absent")
    config["fleet"]["accounts"]["absent"] = str(base / "home/absent")
    roster.fleet_yaml.parent.mkdir(parents=True)
    roster.fleet_yaml.write_text(yaml.safe_dump(config, sort_keys=False))
    for bot in bots:
        service = f"{roster_prefix}.{bot}" if bot in missing_units else ""
        directory = roster.bot_runtime(bot)
        (directory / "data").mkdir(parents=True)
        target = f"MANAGER_TMUX=manager\nMANAGER_TMUX_SOCKET={prefix}.manager\n" if bot != "manager" else ""
        (directory / "bot.conf").write_text(
            f"BOT_NAME={bot}\nBOT_ID={bot}\n"
            f"TMUX_SOCKET={prefix}.{bot}\nBOT_SERVICE={service}\n{target}")
    return roster


def _env_tiers(paths, base, fleet):
    """Seed a host-only placeholder, a guarded stub and an explicit empty override (#1226)."""
    from .composer import scaffold_env_files

    home = base / "home"
    if Path.home() != home:
        raise ValueError("environment fixture requires its own home")
    worker = paths.bot_runtime("worker")
    worker.mkdir(parents=True, exist_ok=True)
    for tier, directory in (("host", home), ("root", paths.root), ("fleet", paths.fleet_dir), ("bot", worker)):
        with (directory / ".env").open("x") as output:
            print(f"export CANARY_TIER_{tier.upper()}={tier}", file=output)
            print(f"export CANARY_TIER_CONTEST={tier}", file=output)
            if tier == "host":
                print("export CANARY_TIER_GUARDED=host\nexport CANARY_TIER_BLANK=host", file=output)
                print(f"export GITHUB_PAT={HOST_PLACEHOLDER}", file=output)
            if tier == "fleet":
                print("export CANARY_TIER_GUARDED=", file=output)
    scaffold_env_files(fleet, paths)
    with (paths.fleet_dir / ".env").open("a") as output:
        print("export CANARY_TIER_BLANK=", file=output)
    # Check the compositor's bytes here. Public explain deliberately omits
    # values, and the scenario independently checks what the worker received.
    resolved = paths.env_resolved("worker")
    for key, value in TIER_LABELS.items():
        row = resolved.get("CANARY_TIER_" + key)
        if row is None or row.value != value:
            raise ValueError(f"canary compositor disagrees on tier fixture {key}")


def _render(paths, prefix, base, *, worker_activity=None, manager_dialog=False, with_legacy_pulse=False,
            with_env_tiers=False, slow_manager=False, tokenless_bridge=False):
    import yaml

    from . import composer
    from .config import load_fleet
    from .config_plan import ConfigPlanBuilder
    from .config_units import unit_family
    from .supervision import build_supervision_spec, render_launchd_plist, render_systemd_unit

    manifest = paths.fleet_yaml
    manifest.parent.mkdir(parents=True)
    # The original supervisor reads the documented block layout. A one-line
    # JSON manifest makes it fall back to scanning every directory (#415).
    config = _manifest(base, prefix, worker_activity=worker_activity)
    worker = config["fleet"]["bots"]["worker"]
    worker["env"]["CANARY_RECORD_TIERS"] = "1" if with_env_tiers else "0"
    if with_env_tiers:
        # Use a shipped declaration that also works with the empty MCP
        # catalog required by the offline reload fixtures.
        worker["git_credentials"] = {"example-canary": "GITHUB_PAT"}
    manager = config["fleet"]["bots"]["manager"]
    manager["env"]["CANARY_SLOW_MANAGER"] = "1" if slow_manager else "0"
    if manager_dialog:
        manager["startup_prompt"] = "Canary startup for {{ bot_id }}"
        manager["env"].update(
            CANARY_MANAGER_DIALOG="1", KEEPALIVE_ACTIVE_WINDOW_S="1",
            OBSERVABILITY_PANE_UNKNOWN_THRESHOLD="1", OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD="1")
    manager["env"]["CANARY_RECORD_UNIT_ALERTS"] = "1" if with_legacy_pulse else "0"
    if tokenless_bridge:
        # A handle alone enables the readiness check. Channels, plugins and
        # chat destinations stay empty. Only the manager expects this omission.
        for name, bot in config["fleet"]["bots"].items():
            bot["telegram"] = {"handle": f"example_{name}", "token_env": "CANARY_ABSENT_TOKEN"}
            bot["env"]["OBSERVABILITY_BRIDGE_DOWN_GRACE"] = "0"
        manager["env"]["EXPECT_NO_TOKEN"] = "1"
    manifest.write_text(yaml.safe_dump(config, sort_keys=False))
    fleet, defaults = load_fleet(manifest)
    if with_env_tiers:
        _env_tiers(paths, base, fleet)
    if (worker_activity or manager_dialog) and fleet.plugins.required:
        raise ValueError("activity fixture must be plugin-free")
    rosters = {FLEET: paths}
    if with_legacy_pulse:
        # Pulse one view per fresh installation. Episode history is shared
        # by bot name, so alternating views could re-arm a quiet alert.
        for name, missing in ((LEGACY, ("worker",)), (PAIRED, ("absent",)), (OUTAGE, ("worker", "absent"))):
            rosters[name] = _pulse_roster(paths, prefix, base, name=name, missing_units=missing)
    builder = ConfigPlanBuilder(paths.root, fleets=tuple(rosters), effects={
        "fleet_manifests": {name: str(p.fleet_yaml) for name, p in rosters.items()}, "units": []})
    builder.effects["fleet_sources"] = {}
    for name, roster in rosters.items():
        builder.effects["fleet_sources"][name] = {
            kind: {"path": str(path), "sha256": builder.input_content(path)}
            for kind, path in (("fleet", roster.fleet_yaml), ("projects", roster.projects_yaml))}

    def family(directory, label, *, scope, phase, bot=None):
        files = {}
        for suffix in (".plist", ".service"):
            path = directory / (label + suffix)
            files[path.name] = (path.read_bytes(), path.stat().st_mode & 0o777)
            builder.file(path, files[path.name][0], mode=files[path.name][1])
        builder.effects["units"].extend(unit_family(
            files, destination=directory, scope=scope, phase=phase,
            fleet=None if scope == "host" else FLEET, bot=bot))

    for name in BOTS:
        bot = fleet.bots[name]
        directory = paths.bot_runtime(name)
        for sub in ("memory", "projects", "data/events", "logs", ".claude/skills", ".cli/bin"):
            (directory / sub).mkdir(parents=True)
        (directory / ".cli/bin/claudlobby").symlink_to(paths.package.installation.cli)
        spec = build_supervision_spec(bot, fleet, paths)
        # A user manager can supply its own HOME and TMPDIR. Pin both at
        # render time, before the launcher's very first read of an env tier.
        spec = replace(spec, environment={**spec.environment, "HOME": str(base / "home"),
                                           "TMPDIR": str(base / "tmp"),
                                           "PLANE_SOCKET": str(paths.root / "state/plane/ingest.sock"),
                                           "PLANE_EMIT_DISABLED": "0"})
        files = composer.render_bot_files(bot, fleet, paths)
        files[spec.label + ".service"] = composer.RenderedFile(render_systemd_unit(
            spec, boot_delay_s=composer.bot_boot_delay_s(bot, fleet, paths)))
        files[spec.label + ".plist"] = composer.RenderedFile(render_launchd_plist(spec))
        for relative, item in files.items():
            if item is None:
                continue
            output = directory / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(item.content)
            output.chmod(item.mode)
            if relative not in (spec.label + ".service", spec.label + ".plist"):
                builder.file(output, item.content.encode(), mode=item.mode)
        family(directory, spec.label, scope="bot", phase="bots", bot=name)
    family(composer.compose_host_timers(paths), prefix + "-plane-daemon", scope="host", phase="ingest")
    # Freeze the shipped service command for explicit one-shot runs only.
    # Never install a timer or let a scheduler start work during teardown.
    timers = composer.compose_fleet_timers(
        fleet, paths, {"jobs": {"keepalive": defaults["jobs"]["keepalive"]}})
    family(timers, prefix + ".keepalive", scope="fleet", phase="producers")
    return builder.freeze(paths.package.source_revision)


def prepare(base, prefix, resources, placement, *, with_undeclared_dir=False, worker_activity=None,
            manager_dialog=False, with_legacy_pulse=False, with_projects=False, with_env_tiers=False,
            slow_manager=False, tokenless_bridge=False):
    from .activation_identity import scan_registry, identity_bindings_from_registry
    from .active_config import snapshot_from_plan
    from .paths import Paths
    from .plane.db import db_path
    from .plane.ids import ensure_host_uid
    from .plane.migrations import migrate

    installation = Installation(base / "install", base / "data")
    package = Path(__file__).resolve().parent
    install_fixture(installation, resources, package, package.parent / "requirements-runtime.lock",
                    empty_mcp=bool(worker_activity or manager_dialog))
    _commit(installation.source)
    selected = get_resources(installation=installation)
    agent = base / "claude"
    agent.write_bytes(f"#!{installation.environment}/bin/python -I\n".encode()
                      + (package / "canary_agent.py").read_bytes())
    agent.chmod(0o700)
    for bot in BOTS:
        for pipe in agent_pipes(bot, worker_activity, with_legacy_pulse):
            os.mkfifo(base / pipe, 0o600)
    # Match the concurrent sender control's terminal. The offline agent
    # echoes every byte, so the prompt must stay visible through the trailer.
    (base / "home" / ".tmux.conf").write_text("set -g default-size 250x60\n")
    for bot in BOTS:
        (base / "home" / bot).mkdir()
    root = installation.data_root
    paths = Paths(root, package=selected, fleet_dir=root / "local" / FLEET)
    rendered = _render(paths, prefix, base, worker_activity=worker_activity,
                       manager_dialog=manager_dialog, with_legacy_pulse=with_legacy_pulse,
                       with_env_tiers=with_env_tiers, slow_manager=slow_manager, tokenless_bridge=tokenless_bridge)
    if with_projects:
        _projects(paths.bot_runtime("worker") / "projects")
    if with_undeclared_dir:
        # Model residue outside the plan before publication. No unit, account
        # or server. Even an accidental probe names a private canary socket.
        leftover = paths.bot_runtime("retired")
        leftover.mkdir()
        (leftover / "bot.conf").write_text(f"TMUX_SOCKET={prefix}.retired\n")
    with sqlite3.connect(db_path(root)) as conn:
        migrate(conn)
    ensure_host_uid(root / "state")
    rows = scan_registry(rendered, package=selected)
    identities = identity_bindings_from_registry(rendered, rows, package=selected)
    return snapshot_from_plan(rendered, installation, selected.source_revision,
                              identities=identities, supervision=placement)
