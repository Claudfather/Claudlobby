"""Render reviewed configuration without writing generated runtime paths.

The Git candidate renders its own code/resources with final runtime paths.
Callers supply the host's exact fleet Paths, including external declarations;
the updater reconciles that coverage with native consumers. Source authoring,
enrollment and registry receipts remain with their canonical owners.

A render reads the `.env` levels for its on/off switches alone. It records what
those resolved to and never the files, so a key can be saved or removed at any
moment of an update (#3401).
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile

from . import claudron_compat, dotenv, env_tiers
from . import composer as compose
from .active_config import read_current_config
from .config import decode_fleet_snapshot, host_override_path, host_unit_name
from .config_plan import ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError, RenderedConfiguration
from .config_units import job_units, unit_family
from .context import Context
from .paths import Paths, unnamed_team_files
from .resources import selected_cli
from .runtime_admission import RESIDENT_UNIT_PHASES
from .validator import validate


def _snapshot(source: Path) -> dict[str, tuple[bytes, int]]:
    """Freeze authored files; reject cycles/special files rather than hanging."""
    files = {}

    def walk(directory: Path, prefix: str, ancestors: frozenset[Path]):
        resolved = directory.resolve(strict=True)
        if resolved in ancestors:
            raise PlanError(f"cyclic runtime asset directory: {directory}")
        for child in sorted(directory.iterdir()):
            name = prefix + child.name
            if child.is_dir():
                walk(child, name + "/", ancestors | {resolved})
            elif child.is_file():
                files[name] = (child.read_bytes(), child.stat().st_mode & 0o777)
            else:
                raise PlanError(f"unreadable or special runtime asset: {child}")

    if source.is_dir():
        walk(source, "", frozenset())
    return files


def _with_committed_mode(name, item, previous):
    # Temporary generated files and fresh Git checkouts inherit the caller's
    # umask. Editing a mission does not authorize changing their published modes.
    return (item[0], previous[name]["mode"]) if name in previous else item


def _stage_timers(builder, generated, destination, committed_trees, **scope):
    previous = committed_trees.get(str(destination), {})
    files = {name: _with_committed_mode(name, item, previous)
             for name, item in _snapshot(generated).items()}
    builder.effects["units"].extend(job_units(files, destination=destination, **scope))
    builder.tree(destination, files)


def _inputs(builder: ConfigPlanBuilder, paths: Paths) -> None:
    for path in (paths.fleet_yaml, paths.projects_yaml, paths.overlay_library,
                 paths.legacy_overlay_voices, paths.overlay_templates):
        builder.input(path)


def _tiers(paths, fleet=None, bots=()):
    """One scope's `.env` levels as the runtime lists them, once every file a bot reads as it starts opens.

    ``bots``: the folders of the team's bots, whose own level sets no switch of a render and stops a start
    as the others do. A file that cannot be opened raises LevelUnopened. The render and the comparison both
    ask here, so a file that makes the one start over always stops the other.
    """
    tiers = env_tiers.read_tiers(paths, fleet_name=fleet)
    for path in [tier.path for tier in tiers if tier.exists] + [Path(bot) / ".env" for bot in bots]:
        try:
            if os.path.isfile(path):
                path.open("rb").close()
        except FileNotFoundError:
            pass  # gone since it was listed: it sets nothing
        except OSError as exc:
            raise LevelUnopened(path, exc.strerror) from exc
    return tiers


def _levels(tiers, scope):
    """What those levels say for the switches of ``scope``, and nothing else they hold. One that is not
    text is left out with a warning, as at every other compose."""
    found = env_tiers.cascade(tiers)
    return {name: found[name] for name in compose.ENV_SWITCHES[scope] if name in found}


def changed_switches(rendered, package):
    """Each switch whose `.env` levels say something else now than when ``rendered`` was made.

    ``package`` is the one that rendered it; a render that was never kept is compared as well. A row holds
    the team (None for the computer), the switch, what it was and is now ("0", "1" or None for neither),
    and the file that sets it now, if one does.
    A render from before the switches were recorded has none to compare. Raises LevelUnopened, before any
    other error, for a file that no bot could start with, and when a level is not text.
    """
    recorded = rendered.effects.get("switches")
    if recorded is None:
        return []
    root = package.installation.data_root
    teams, rows = {}, []
    for name, manifest in sorted(rendered.effects["fleet_manifests"].items(), key=lambda item: item[1]):
        directory = Path(manifest).parent
        teams[name] = Paths(root, package=package, fleet_dir=None if directory == root else directory)
    scopes = {None: _tiers(next(iter(teams.values()), Paths(root, package=package)))}
    for name, paths in teams.items():
        scopes[name] = _tiers(paths, name, [folders[0] for bot, folders in rendered.effects["bot_paths"].items()
                                            if bot.startswith(name + "/")])
    for tiers in scopes.values():
        for tier in tiers:
            if tier.exists:
                dotenv.read(tier.path)  # one that is not text says so, never that it sets nothing
    for team, tiers in scopes.items():
        levels = _levels(tiers, "host" if team is None else "fleet")
        before = recorded["host"] if team is None else recorded["fleets"][team]
        now = compose._switch_env(levels, levels)
        rows += [{"team": team, "switch": name, "was": before.get(name), "now": now.get(name),
                  "file": str(levels[name].path) if name in levels else None}
                 for name in sorted({*before, *now}) if before.get(name) != now.get(name)]
    return rows


def _access(builder, bot, fleet) -> Path | None:
    fresh = compose.compose_access_json(bot, fleet)
    if fresh is None:
        return None
    target = Path.home() / compose.telegram_channel_rel(bot.telegram.handle) / "access.json"
    builder.input(target)  # the merge reads runtime-owned pending/access fields
    if target.exists():
        existing = json.loads(target.read_text())
        if not isinstance(existing, dict):
            raise PlanError(f"channel access is not an object: {target}")
        fresh = compose.reconcile_access_content(existing, fresh, bot, fleet)
    builder.file(target, (json.dumps(fresh, indent=2) + "\n").encode(), mode=0o600)
    return target


def _bot(builder, context, bot, delay, cascade, log, *, manifest_sha256, committed_trees) -> None:
    paths, fleet = context.paths, context.fleet
    directory = paths.bot_runtime(bot.bot_id)
    paths.assert_writable(directory)
    for relative in ("", ".claude", ".cli", ".cli/bin", "memory", "projects",
                     "data", "data/events", "logs", "mounts"):
        builder.directory(directory / relative)
    rendered = compose.render_bot_files(bot, fleet, paths, boot_delay_s=delay, cascade=cascade,
                                        manifest_sha256=manifest_sha256)
    unit_name = f"{fleet.service_prefix}.{bot.bot_id}"
    family = {name: (rendered[name].content.encode(), rendered[name].mode)
              for name in (unit_name + ".service", unit_name + ".plist")}
    builder.effects["units"].extend(unit_family(
        family, destination=directory, scope="bot", phase="bots",
        fleet=fleet.name, bot=bot.bot_id))
    tools = {}
    for name, artifact in rendered.items():
        if name.startswith("tools/"):
            if artifact is not None:
                tools[name.removeprefix("tools/")] = (artifact.content.encode(), artifact.mode)
        elif artifact is None:
            builder.remove(directory / name)
        else:
            builder.file(directory / name, artifact.content.encode(), mode=artifact.mode)
    builder.tree(directory / "tools", tools)
    installation = paths.package.installation
    builder.symlink(directory / ".cli/bin/claudlobby",
                    selected_cli(installation=installation))

    skills = compose.resolve_effective_skills(
        bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots())
    sources = compose.resolve_skill_sources(paths, skills, log)
    frozen = {}
    skill_tree = directory / ".claude/skills"
    previous_skills = committed_trees.get(str(skill_tree), {})

    library = paths.package.library
    package_root = library.resolve() if previous_skills else None

    def stage_skill(name, source, asset):
        item = (asset.content, asset.mode)
        if (package_root is not None and source.is_relative_to(library)
                and asset.resolved.is_relative_to(package_root)):
            item = _with_committed_mode(name, item, previous_skills)
        frozen[name] = item

    for leaf, source in sources.items():
        snapshot = builder.input_assets(source)
        if "SKILL.md" in snapshot:
            # The library's neutral model_tier/context, translated for this
            # bot's agent CLI (#3312); a skill without them keeps its bytes.
            asset = snapshot["SKILL.md"]
            try:
                text = asset.content.decode("utf-8")
                handed = compose.skill_text_for_bot(text, bot, skill=leaf, log=log)
            except UnicodeDecodeError:
                handed = text = None
            except ValueError as exc:
                raise PlanError(f"bot {bot.bot_id!r}: {exc}") from exc
            if handed != text:
                snapshot["SKILL.md"] = replace(asset, content=handed.encode("utf-8"))
        for name, item in snapshot.items():
            stage_skill(f"{leaf}/{name}", source / name, item)
    # Each shared partial sits beside the copied skills, as in library/skills/,
    # so a skill's ../_<name>.md link resolves in the bot's copy too.
    for name, partial in paths.skill_partials().items():
        stage_skill(name, partial, builder.input_asset(partial))
    builder.tree(skill_tree, frozen)

    mounts = directory / "mounts"
    if mounts.exists():
        for child in mounts.iterdir():
            if child.is_symlink() and child.name not in bot.mounts:
                builder.remove(child)
    for name, target in compose.resolve_mount_sources(bot, directory, log).items():
        builder.symlink(mounts / name, target)
    access = _access(builder, bot, fleet)
    # Every path staged for this bot sits in its directory or is its channel
    # access file; config diff names the bots a content change reaches (#2449).
    builder.effects["bot_paths"][f"{fleet.name}/{bot.bot_id}"] = [
        str(path) for path in (directory, access) if path is not None]


def render_git_configuration(fleet_paths: list[Paths], *, revision: str, root: Path | None = None,
                             package=None, log=lambda message: None,
                             validation_warning=None, declaration_edit=None, rewritten=None) -> RenderedConfiguration:
    """Render candidate resources once with final installation paths, without a release seal.

    `root` and `package` name the computer itself. The list of teams may be
    empty, for a computer started with no team; then they are required and the
    plan holds the computer's own host resources only.
    `rewritten` maps each settings file that this update rewrites by itself to its bytes now and then
    (`connector_conversion`); it is published with the rest.
    """
    if fleet_paths:
        root = fleet_paths[0].root if root is None else root
        package = fleet_paths[0].package if package is None else package
    elif root is None or package is None:
        raise PlanError("select the declared host fleets before rendering configuration")
    installation = package.installation
    if (installation is None or installation.data_root != root
            or package.source_revision != revision or package.artifact_id):
        raise PlanError("Git rendering requires the exact candidate installation/revision binding")
    builder = ConfigPlanBuilder(installation.data_root, effects={})
    return _render_configuration(fleet_paths, builder, root=root, package=package, log=log,
                                 validation_warning=validation_warning, declaration_edit=declaration_edit,
                                 rewritten=rewritten).freeze(revision)


def _render_configuration(fleet_paths, builder, *, root, package, log, validation_warning, declaration_edit,
                          rewritten=None, as_it_was=False):
    """Render the managed Git candidate using final runtime paths. With ``as_it_was`` the teams are read from the
    ``rewritten`` files' bytes of now, and all else is as with the new ones: what differs then is what a bot gets."""
    if any(paths.root != root or paths.package != package or paths.seed for paths in fleet_paths):
        raise PlanError("configuration fleets must share one data root and candidate package")
    manifests = {paths.fleet_yaml.resolve() for paths in fleet_paths}
    edited_path = declaration_edit[0] if declaration_edit is not None else None
    if edited_path is not None and edited_path not in manifests:
        raise PlanError("reviewed declaration is outside the original fleet scope")
    edits = {**(rewritten or {}), **({edited_path: declaration_edit[1:]} if declaration_edit is not None else {})}
    if len(manifests) != len(fleet_paths):
        raise PlanError("duplicate fleet declaration in host plan")
    # Local declarations are host-owned. Vault discovery alone does not establish
    # host ownership, so those are supplied explicitly by the enrollment owner.
    missing = unnamed_team_files(root, manifests)
    if missing:
        raise PlanError("host plan omits local fleet declarations: " + ", ".join(map(str, missing)))
    policy = host_override_path()
    builder.input(policy)
    builder.input(Path.home() / ".gitconfig")
    contexts = []
    guard_manifests = []
    source_digests = {}
    levels = {}
    migration_reader = claudron_compat.vault_migration_reader()
    for paths in sorted(fleet_paths, key=lambda item: str(item.fleet_yaml)):
        _inputs(builder, paths)
        fleet_content, fleet_digest = builder.input_snapshot(paths.fleet_yaml)
        projects_content, projects_digest = builder.input_snapshot(paths.projects_yaml)
        if paths.fleet_yaml in edits:
            original, replacement = edits[paths.fleet_yaml]
            if fleet_content != original:
                raise ConfigInputChanged("the reviewed declaration changed during rendering")
            fleet_digest = builder.edit_declaration(paths.fleet_yaml, original, replacement)
            fleet_content = original if as_it_was else replacement
        elif fleet_content is None:
            if edited_path is not None:
                raise ConfigInputChanged("a published team declaration disappeared during rendering")
            raise PlanError(f"fleet.yaml not found at {paths.fleet_yaml}")
        (fleet, defaults), document = decode_fleet_snapshot(paths.fleet_yaml, fleet_content, projects_content)
        guard_manifests.append(compose.HostGuardInputs.capture(document))
        if paths.fleet_name is not None and fleet.name != paths.fleet_name:
            raise PlanError(f"requested fleet {paths.fleet_name!r}, but frozen {paths.fleet_yaml} "
                            f"declares {fleet.name!r}")
        context = Context(paths, fleet, defaults)
        for source in compose.manifest_inputs(context.fleet, paths).values():
            builder.input(source)
        for bot in context.fleet.bots.values():
            builder.input(compose.account_settings_path(bot, context.fleet, paths))
        # Before the checks, which read these files too and would refuse in other words.
        levels[fleet.name] = _levels(_tiers(paths, fleet.name, map(paths.bot_runtime, fleet.bots)), "fleet")
        report = validate(context.fleet, paths, migration_reader=migration_reader)
        if report.has_errors:
            raise PlanError("invalid fleet configuration: " + "; ".join(map(str, report.errors)))
        if validation_warning is None:
            for _, warning in report.categorized():
                log(str(warning))
        else:
            for row in report.without_text(context.fleet.name):
                validation_warning(row)
        contexts.append(context)
        source_digests[fleet.name] = {"fleet.yaml": fleet_digest, "projects.yaml": projects_digest}
    names = [context.fleet.name for context in contexts]
    prefixes = [context.fleet.service_prefix for context in contexts]
    if len(set(names)) != len(names) or len(set(prefixes)) != len(prefixes):
        raise PlanError("fleet names and service prefixes must be unique on the selected host")
    builder.fleets = tuple(sorted(names))
    # The computer's own through its first team's levels, as its units always were.
    levels[None] = _levels(_tiers(contexts[0].paths if contexts else Paths(root, package=package)), "host")
    switches = {scope: compose._switch_env(found, found) for scope, found in levels.items()}
    builder.effects = {
        "host_policy_path": os.path.abspath(policy),
        "fleet_manifests": {c.fleet.name: str(c.paths.fleet_yaml) for c in contexts},
        "fleet_sources": {c.fleet.name: {
            "fleet": {"path": str(c.paths.fleet_yaml), "sha256": source_digests[c.fleet.name]["fleet.yaml"]},
            "projects": {"path": str(c.paths.projects_yaml), "sha256": source_digests[c.fleet.name]["projects.yaml"]},
        } for c in contexts},
        "restart_bots": [f"{c.fleet.name}/{bot}" for c in contexts for bot in c.fleet.bots],
        # No update reads restart_bots: one that applies something restarts every
        # running bot, whatever changed, so the list is every declared bot (#2449).
        "restart_reason": "an update that has something to apply stops every running bot and "
                          "starts it again; a stopped bot stays stopped",
        "bot_paths": {},
        "reload_supervision": True,
        "coverage": "declared fleets; activation must reconcile enrolled consumers",
        "units": [],
        # What the units and bot.conf files below were rendered from. Never an input: an update
        # renders again for a change before its approval, and publishes what was approved after it.
        "switches": {"host": switches.pop(None), "fleets": switches},
    }
    if rewritten:
        builder.effects["rewritten"] = sorted(map(str, rewritten))
    committed_trees = {}
    if edited_path is not None:
        builder.effects["authored_edit"] = str(edited_path)
        current = read_current_config(root, installation=package.installation, revision=package.source_revision)
        committed_trees = {row["target"]: row["state"]["files"] for row in current["owned_outputs"]
                           if row["state"]["kind"] == "tree"}
    managers_total = sum(len(c.fleet.manager_bots()) for c in contexts)
    managers_before = workers_before = 0
    with tempfile.TemporaryDirectory(prefix="claudlobby-render-") as temporary:
        scratch = Path(temporary)
        for index, context in enumerate(contexts):
            fleet, paths = context.fleet, context.paths
            manifest_sha256 = source_digests[fleet.name]["fleet.yaml"]
            bases = (managers_before, managers_total + workers_before)
            for bot in fleet.bots.values():
                delay = compose.bot_boot_delay_s(bot, fleet, paths, bases=bases)
                _bot(builder, context, bot, delay, levels[fleet.name], log,
                     manifest_sha256=manifest_sha256, committed_trees=committed_trees)
            managers_before += len(fleet.manager_bots())
            workers_before += len(fleet.bots) - len(fleet.manager_bots())
            try:
                timers = compose.compose_fleet_timers(
                    fleet, paths, context.merged_defaults, output_dir=scratch / str(index),
                    require_complete=True, cascade=levels[fleet.name])
            except compose.FleetTimerCompositionError as exc:
                raise PlanError(f"cannot stage {fleet.name} fleet timers: {exc}") from exc
            paths.assert_writable(paths.runtime_fleet / "timers")
            _stage_timers(builder, timers, paths.runtime_fleet / "timers", committed_trees,
                          scope="fleet", fleet=fleet.name)
            if paths.shared_docs:
                for name in ("planning/active", "planning/completed", "decisions", "knowledge", "runbooks"):
                    builder.directory(paths.assert_writable(paths.shared_docs / name))
            provenance = compose.manifest_provenance(fleet, paths, declaration_digests=source_digests[fleet.name])
            builder.file(paths.runtime / "composed.json",
                         (json.dumps(provenance, sort_keys=True, indent=2) + "\n").encode())
        host = scratch / "host"
        # Host resources take no team; a computer with no team renders them alone.
        paths = contexts[0].paths if contexts else Paths(root, package=package)
        timers = compose.compose_host_timers(paths, output_dir=host, cascade=levels[None])
        paths.assert_writable(root / "runtime/_host/timers")
        _stage_timers(builder, timers, root / "runtime/_host/timers", committed_trees,
                      scope="host", resident_phases={host_unit_name(name): phase
                                                     for name, phase in RESIDENT_UNIT_PHASES.items()})
        for render in (compose.compose_host_bot_handles, compose.compose_host_mention_allowlist):
            result = render(paths, output_dir=host, manifests=guard_manifests)
            paths.assert_writable(root / "runtime/_host" / result.name)
            builder.file(root / "runtime/_host" / result.name, result.read_bytes())
    return builder
