"""Render reviewed configuration without writing generated runtime paths.

The Git candidate renders its own code/resources with final runtime paths.
Callers supply the host's exact fleet Paths, including external declarations;
the updater reconciles that coverage with native consumers. Source authoring,
enrollment and registry receipts remain with their canonical owners.

A render records effective switches, never the contents of an environment file.
A typed restore also checks that no level overrides its launch settings.
Credential values remain live (#3401).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import tempfile

from . import agent_cli, claudron_compat, dotenv, env_tiers
from . import composer as compose
from .active_config import read_current_config
from .config import decode_fleet_snapshot, host_jobs_snapshot, host_override_path, host_unit_name, load_fleet
from .config_plan import (ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError,
                          RenderedConfiguration, check_launch_overrides)
from .git_update import _first_upgrade_source, links_into
from .config_units import job_units, unit_family
from .context import Context
from .loader import library_item, parse_frontmatter
from .paths import Paths, unnamed_team_files
from .standalone.resources import selected_cli
from .runtime_admission import RESIDENT_UNIT_PHASES, verify_required_plugins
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


def render_fleet_equipment(paths: Paths) -> dict[str, dict[str, tuple[bytes, int]]]:
    """Private, memory-only inventory by bot and relative path. Never a launch plan.

    Use the same authoring, overlay, snapshot and mode rules as Git staging.
    No unit, grant, credential, native state or activation record is produced.
    """
    fleet, _ = load_fleet(paths.fleet_yaml, projects_yaml=paths.projects_yaml)
    builder = ConfigPlanBuilder(paths.root, effects={})
    return {bot.bot_id: _stage_equipment(builder, bot, fleet, paths, None, {})
            for bot in fleet.bots.values()}


def _stage_skills(builder, bot, fleet, paths, log, committed_trees, *, skills=None):
    directory = paths.bot_runtime(bot.bot_id)
    layout = agent_cli.for_bot(bot)
    if skills is None:
        skills = compose.resolve_effective_skills(
            bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots())

    def issue(message):
        if not layout.claude_compat:
            raise PlanError(f"bot {bot.bot_id!r}: {message.strip()}")
        if log is not None:
            log(message)

    sources = compose.resolve_skill_sources(paths, skills, issue)
    frozen = {}
    skill_tree = directory / layout.skills
    paths.assert_writable(skill_tree)
    previous_skills = committed_trees.get(str(skill_tree), {})

    library = paths.package.library
    package_root = library.resolve() if committed_trees else None

    def stage_skill(name, source, asset):
        item = (asset.content, asset.mode)
        if (package_root is not None and source.is_relative_to(library)
                and asset.resolved.is_relative_to(package_root)):
            # A file that isn't published yet, such as each of a new bot, has the mode that Git keeps. Another checkout
            # of the same version has other permissions, but the same executable bit.
            item = _with_committed_mode(name, (asset.content, 0o755 if asset.mode & 0o100 else 0o644), previous_skills)
        frozen[name] = item

    for leaf, source in sources.items():
        snapshot = builder.input_assets(source)
        if "SKILL.md" not in snapshot and not layout.claude_compat:
            raise PlanError(f"bot {bot.bot_id!r}: skill {leaf!r} needs SKILL.md")
        if "SKILL.md" in snapshot:
            # Translate the captured copy. The authored grant declarations stay
            # with the policy resolver, independently of native skill metadata.
            asset = snapshot["SKILL.md"]
            try:
                text = asset.content.decode("utf-8")
                handed = layout.skill_text(text, bot=bot, skill=leaf, log=log)
            except UnicodeDecodeError as exc:
                if not layout.claude_compat or leaf == "fleet-ops":
                    raise PlanError(f"bot {bot.bot_id!r}: skill {leaf!r} needs UTF-8 SKILL.md") from exc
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
    # The inline guide and the callable bundle must come from the same capture.
    guide = frozen.get("fleet-ops/SKILL.md")
    if guide is None:
        raise PlanError("the universal fleet-ops skill is unavailable")
    body = library_item(sources["fleet-ops"] / "SKILL.md", *parse_frontmatter(guide[0].decode())).body
    if not body.strip():
        raise PlanError("the universal fleet-ops guide is empty")
    builder.tree(skill_tree, frozen)
    return body, frozen


def _stage_files(builder, directory, rendered):
    tools = {}
    for name, artifact in rendered.items():
        if artifact is None:
            builder.remove(directory / name)
        elif name.startswith("tools/"):
            tools[name.removeprefix("tools/")] = (artifact.content.encode(), artifact.mode)
        else:
            builder.file(directory / name, artifact.content.encode(), mode=artifact.mode)
    builder.tree(directory / "tools", tools)


def _stage_equipment(builder, bot, fleet, paths, log, committed_trees, *, skills=None):
    layout = agent_cli.for_bot(bot)
    body, frozen = _stage_skills(builder, bot, fleet, paths, log, committed_trees, skills=skills)
    rendered = compose.render_equipment_files(bot, fleet, paths, body)
    _stage_files(builder, paths.bot_runtime(bot.bot_id), rendered)
    return {
        **{name: (artifact.content.encode(), artifact.mode) for name, artifact in rendered.items()},
        **{f"{layout.skills}/{name}": item for name, item in frozen.items()},
    }


@dataclass(frozen=True)
class NativePreview:
    """Final paths and contents for one bot, without a publishable update request."""

    files: dict[Path, tuple[bytes, int]]
    links: dict[Path, Path]
    holds: tuple[str, ...]


def native_context(paths: Paths, *, requested=None) -> Context:
    """Bind validation and the bot renders to one authored declaration."""
    source = ConfigPlanBuilder(paths.root, effects={})
    content, _ = source.input_snapshot(paths.fleet_yaml)
    if content is None:
        raise FileNotFoundError(paths.fleet_yaml)
    if not content.strip():
        from .config import EmptyFleetConfigError

        raise EmptyFleetConfigError(paths.fleet_yaml, len(content))
    projects, _ = source.input_snapshot(paths.projects_yaml)
    (fleet, defaults), _ = decode_fleet_snapshot(paths.fleet_yaml, content, projects)
    if any(name is not None and name != fleet.name for name in (requested, paths.fleet_name)):
        raise PlanError("selected fleet differs from the declaration")
    return Context(paths, fleet, defaults)


def render_native_files(paths: Paths) -> dict[str, NativePreview]:
    """Render the resolved fleet for inspection. Never install, grant trust or launch."""
    context = native_context(paths)
    cascade = fleet_switches(context)
    return {bot.bot_id: preview_bot(context, bot, cascade) for bot in context.fleet.bots.values()}


def fleet_switches(context: Context) -> dict:
    paths, fleet = context.paths, context.fleet
    return _levels(_tiers(paths, fleet.name, map(paths.bot_runtime, fleet.bots)), "fleet")


def preview_bot(context: Context, bot, cascade: dict) -> NativePreview:
    paths, fleet = context.paths, context.fleet
    builder = ConfigPlanBuilder(paths.root, effects={"units": [], "bot_paths": {}})
    holds = _bot(builder, context, bot, compose.bot_boot_delay_s(bot, fleet, paths), cascade, None,
                 committed_trees={}, preview=True)
    files, links = {}, {}
    for change in builder.changes.values():
        target, state = Path(change.target), change.after
        if state["kind"] == "file":
            files[target] = (builder.contents[state["sha256"]], state["mode"])
        elif state["kind"] == "tree":
            for name, item in state["files"].items():
                files[target / name] = (builder.contents[item["sha256"]], item["mode"])
        elif state["kind"] == "symlink":
            links[target] = Path(state["target"])
    return NativePreview(files, links, holds)


def _bot(builder, context, bot, delay, cascade, log, *, committed_trees,
         preview=False, published=None) -> tuple[str, ...]:
    paths, fleet = context.paths, context.fleet
    directory = paths.bot_runtime(bot.bot_id)
    paths.assert_writable(directory)
    layout = agent_cli.for_bot(bot)
    skills = compose.resolve_effective_skills(
        bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots())
    body, _ = _stage_skills(builder, bot, fleet, paths, log, committed_trees, skills=skills)
    holds = ()
    external = []
    # An authored project has no stable launcher or service paths before installation.
    project_only = preview and paths.package.installation is None
    if not layout.claude_compat:
        files, holds = layout.preview_runtime(
            replace(context, bot_id=bot.bot_id), delay=delay,
            skills=skills, cascade=cascade)
        if holds and not preview:
            raise PlanError(f"bot {bot.bot_id!r}: cannot publish held {bot.agent_cli} settings")
        rendered = {}
        for target, (text, mode) in files.items():
            paths.assert_writable(target)
            if target.is_relative_to(directory):
                rendered[str(target.relative_to(directory))] = compose.RenderedFile(text, mode)
            else:
                # Freeze the private home mode before placing its hook. Never
                # adopt the mutable credentials, trust or sessions as outputs.
                builder.directory(target.parent, private=True)
                builder.file(target, text.encode(), mode=mode)
                external.append(target)
        rendered.update(compose.render_equipment_files(bot, fleet, paths, body))
        config_dir = Path(layout.project_settings).parent
    else:
        rendered = compose.render_bot_files(bot, fleet, paths, boot_delay_s=delay, cascade=cascade,
                                            project_only=project_only, published=published, fleet_ops_body=body)
        config_dir = ".claude"
    for relative in ("", config_dir, ".cli", ".cli/bin", "memory", "projects",
                     "data", "data/events", "logs", "mounts"):
        builder.directory(directory / relative)
    if layout.project_rules:
        builder.directory(directory / Path(layout.project_rules).parent)
    _stage_files(builder, directory, rendered)
    if project_only:
        return holds
    unit_name = f"{fleet.service_prefix}.{bot.bot_id}"
    family = {name: (rendered[name].content.encode(), rendered[name].mode)
              for name in (unit_name + ".service", unit_name + ".plist")}
    builder.effects["units"].extend(unit_family(
        family, destination=directory, scope="bot", phase="bots",
        fleet=fleet.name, bot=bot.bot_id))
    installation = paths.package.installation
    builder.symlink(directory / ".cli/bin/claudlobby",
                    selected_cli(installation=installation))

    mounts = directory / "mounts"
    if mounts.exists():
        for child in mounts.iterdir():
            if child.is_symlink() and child.name not in bot.mounts:
                if published is not None:
                    raise ConfigInputChanged(
                        "cannot preserve published settings: outputs changed (stale mount)", str(child))
                builder.remove(child)
    for name, target in compose.resolve_mount_sources(bot, directory, log).items():
        builder.mount(mounts / name, target)
    access = _access(builder, bot, fleet) if layout.claude_compat else None
    # External hooks and merged channel access also belong to this bot for
    # restart selection, but only channel access is an input to publication.
    builder.effects["bot_paths"][f"{fleet.name}/{bot.bot_id}"] = [
        str(path) for path in (directory, access, *external) if path is not None]
    return holds


def render_git_configuration(fleet_paths: list[Paths], *, revision: str, root: Path | None = None,
                             package=None, log=lambda message: None,
                             validation_warning=None, declaration_edit=None,
                             published_review=None, update_intent=None, rewritten=None) -> RenderedConfiguration:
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
    if rewritten and published_review is not None:
        raise PlanError("software updates cannot write declarations")
    builder = ConfigPlanBuilder(installation.data_root, effects={})
    _render_configuration(fleet_paths, builder, root=root, package=package, log=log,
                          validation_warning=validation_warning, declaration_edit=declaration_edit,
                          published_review=published_review, update_intent=update_intent, rewritten=rewritten)
    return builder.freeze(revision)


def _publication_basis(installation, current, record, *, restart_notice_enrolled, package):
    """Called in the publishing revision before the verified render is retired.

    The updater owns the lock, supplied record and native inventory. A later
    request can carry this proof only for the very same committed generation.
    """
    from .active_config import snapshot_from_plan
    from .config_evidence import account_settings_digest, compare_settings, named_proof
    from .config_plan import read_rendered
    from .git_update import _canonical_request_id, healthy_done
    from .local_files import unasked

    if (not healthy_done(record) or record.get("finalized") is not True
            or not _canonical_request_id(record.get("request_id"))
            or record.get("git_complete") is not True or record.get("target") != current["revision"]
            or record.get("candidate_config") != current or not current.get("supervision")
            or (current["fleets"] and not current.get("identities"))
            or read_current_config(installation.data_root, installation=installation) != current):
        raise PlanError("published settings unknown: no matching committed generation")
    previous = read_rendered(installation.data_root, record.get("config_fingerprint"))
    if (previous.revision != current["revision"] or len(set(previous.fleets)) != len(previous.fleets)
            or snapshot_from_plan(previous, installation, previous.revision, identities=current["identities"],
                                  supervision=current["supervision"]) != current):
        raise PlanError("published settings unknown: render does not match the publication")
    notice = previous.effects.get("restart_notice")
    if (type(notice) is not bool or restart_notice_enrolled is not notice
            or record.get("restart_notice") != {"on": notice, "job": "in place" if notice else "off"}):
        raise PlanError("published settings unknown: restart notice enrollment is unconfirmed")
    gaps = previous.effects.get("settings_gaps", {})
    settings = named_proof(previous.effects.get("settings_proof"), gaps)
    compare_settings(settings, settings, require_same=True, revision=previous.revision)
    # A software-only render has no new authored Git revision. Keep its
    # approved source references until a fresh configuration is published.
    review = previous.effects.get("published_review", {})
    inherited = {key: review[key] for key in ("resources", "host_defaults") if key in review}
    files = previous.effects.get("local_files")
    if files and not (record.get("require_clean") or record.get("update_intent")):  # those refuse such a change, or ask
        files = unasked((record.get("publication_basis") or {}).get("local_files"), files)
    return {**inherited, "publication": current["fingerprint"], "revision": previous.revision, "render": previous.fingerprint,
            "request_id": record["request_id"], "settings": settings, "restart_notice": notice,
            "account_settings": account_settings_digest(previous, package), **({"gaps": gaps} if gaps else {}),
            **({"local_files": files} if files else {})}


def _published_resources(fleet_paths, resources):
    """Recover only local Markdown resources with a verified published digest."""
    import re
    import subprocess
    from .config_plan import _digest
    from .git_projects import _env

    selected = {paths.overlay_library / "resources": {} for paths in fleet_paths}
    for name, source in resources.items():
        path = Path(name)
        owners = [root for root in selected if path.is_relative_to(root)]
        if (len(owners) != 1 or path.suffix != ".md" or path.resolve() != path or not path.is_file()
                or not isinstance(source, dict) or not re.fullmatch(r"[a-f0-9]{4,64}", source.get("commit", ""))
                or not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", ""))):
            raise ConfigInputChanged("cannot verify published resource source", name)
        content = path.read_bytes()
        if _digest(content) != source["sha256"]:
            result = subprocess.run(
                ["git", "--no-optional-locks", "cat-file", "blob", f"{source['commit']}:./{path.name}"],
                cwd=path.parent, env=_env(), capture_output=True)
            if result.returncode or _digest(result.stdout) != source["sha256"]:
                raise ConfigInputChanged("cannot recover published resource from local Git history", name)
            content = result.stdout
        selected[owners[0]][path] = content
    return [replace(paths, published_resources=selected[paths.overlay_library / "resources"]) for paths in fleet_paths]


@env_tiers.places_kept()
def _render_configuration(fleet_paths, builder, *, root, package, log, validation_warning, declaration_edit,
                          published_review=None, update_intent=None, rewritten=None, as_it_was=False, before=None):
    """Render the managed Git candidate using final runtime paths. With ``as_it_was`` the teams are read from the
    ``rewritten`` files' bytes of now, and all else is as with the new ones: what differs then is what a bot gets.
    ``before`` has another text for those files that is read instead.
    With ``published_review`` too, both are only compared: a software update writes no such file, and what would refuse the
    version anyway does so as the files are."""
    from . import local_files
    from .config_evidence import account_after_start, account_digest, compare_settings, own_files, refused_inputs, settings_proof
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
    published = None
    if published_review is not None:
        if declaration_edit is not None:
            raise PlanError("software updates cannot write declarations")
        current = read_current_config(root, installation=package.installation)
        if (published_review.get("publication") != current["fingerprint"]
                or published_review.get("revision") != current["revision"]):
            raise ConfigInputChanged("the selected publication changed")
        published = {Path(item["manifest"]): item for item in current["fleets"].values()}
        if ({path.resolve() for path in published} != manifests or len(published) != len(current["fleets"])
                or any(paths.fleet_yaml not in published or not paths.fleet_yaml.is_file() for paths in fleet_paths)):
            raise PlanError("requested fleet paths differ from the selected publication")
        if published_review.get("resources"):
            fleet_paths = _published_resources(fleet_paths, published_review["resources"])
    policy = host_override_path()
    host_jobs, prefix = host_jobs_snapshot(
        policy, builder.input_snapshot(policy, retain=False)[0],
        published_times=(published_review or {}).get("host_defaults"))
    builder.input(Path.home() / ".gitconfig")
    contexts = []
    guard_manifests = []
    source_digests = {}
    accounts, accounts_after_start, account_plugins = {}, {}, {}
    account_policies = {}
    charters = {}
    copied_voices = set()
    restore_levels = set()
    levels, tier_order = {}, {}

    def resolve(paths, name=None, bots=()):
        tiers = _tiers(paths, name, bots)
        if update_intent is not None and name is not None:
            restore_levels.update(str(tier.path) for tier in tiers if tier.path is not None)
        tier_order[name or ""] = [(tier.tier, str(tier.path)) for tier in tiers]
        levels[name] = _levels(tiers, "host" if name is None else "fleet")

    migration_reader = claudron_compat.vault_migration_reader()
    linked = []
    managed = [root / "state", root / "runtime", *(team.runtime for team in fleet_paths)]
    if package.installation is not None:
        managed.append(package.installation.directory)
    for paths in sorted(fleet_paths, key=lambda item: str(item.fleet_yaml)):
        _inputs(builder, paths)
        for path in (paths.fleet_yaml, paths.projects_yaml):
            state = builder.inputs[str(path)]["state"]
            if state["node"]["kind"] == "symlink":
                resolved = Path(state["resolved"])
                linked.append(resolved)
                if any(links_into(resolved, directory) for directory in managed):
                    raise PlanError("linked declaration points into managed files")
        if published is None:
            fleet_content, fleet_digest = builder.input_snapshot(paths.fleet_yaml)
            projects_content, projects_digest = builder.input_snapshot(paths.projects_yaml)
        else:
            item = published[paths.fleet_yaml]
            fleet_content, fleet_digest = builder.published_input(paths.fleet_yaml, item["fleet"])
            projects_content, projects_digest = builder.published_input(paths.projects_yaml, item["projects"])
        if paths.fleet_yaml in edits:
            original, replacement = edits[paths.fleet_yaml]
            if fleet_content != original:
                raise ConfigInputChanged("the reviewed declaration changed during rendering")
            if published is None:
                fleet_digest = builder.edit_declaration(paths.fleet_yaml, original, replacement)
            fleet_content = replacement if not as_it_was else (before or {}).get(paths.fleet_yaml, original)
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
        for name, source in compose.manifest_inputs(context.fleet, paths).items():
            builder.input(source)
            if update_intent is not None and name == "mission_file":
                # A link followed by ".." can select a different file at launch
                # than the normalized input path that publication rechecks.
                if ".." in Path(fleet.mission_file).parts:
                    raise PlanError("choose a fleet.mission_file inside the fleet without '..'")
                node = builder.inputs[os.path.abspath(source)]["state"]["node"]
                if node.get("content", node)["kind"] not in {"file", "absent"}:
                    raise PlanError("fleet.mission_file points to a directory. Choose a regular file.")
        if not (paths.overlay_templates / "claude.md.j2").is_file():
            builder.input(paths.base_templates / "claude.md.j2")
        for bot in context.fleet.bots.values():
            layout = agent_cli.for_bot(bot)
            account = layout.account_settings(bot, context.fleet, paths)
            held, _ = builder.input_snapshot(account, retain=False)
            path = os.path.abspath(account)
            state = builder.inputs[path]["state"]
            if layout.claude_compat:
                if after := account_after_start(state, held):
                    accounts_after_start[path] = after
                _, plugins, marketplaces = account_plugins.setdefault(path, (held, set(), {}))
                plugins.update(compose.required_plugins(bot, context.fleet))
                marketplaces.update(context.fleet.plugins.marketplaces)
            else:
                account_policies[path] = local_files.exact_account(state["node"])
            if update_intent is not None:
                directory = paths.bot_runtime(bot.bot_id)
                check_launch_overrides(bot.env)
                check_launch_overrides(bot.secret_files)
                restore_levels.add(str(directory / ".env"))
                accounts[str(directory)] = str(account)
                if charter := compose.fleet_charter(fleet, paths):
                    charters[str(directory)] = str(charter)
                try:
                    if layout.claude_compat:
                        verify_required_plugins(account.parent, compose.required_plugins(bot, context.fleet), directory)
                except ValueError as exc:
                    raise PlanError(f"{fleet.name}/{bot.bot_id}: {exc}. Provision the required plugins "
                                    "before updating") from exc
            if bot.voice and (voice := paths.find_voice_file(bot.voice)):
                builder.input(voice)
                if not voice.is_relative_to(paths.base_voices):
                    copied_voices.add(os.path.abspath(voice))
        # Before the checks, which read these files too and would refuse in other words.
        resolve(paths, fleet.name, map(paths.bot_runtime, fleet.bots))
        report = validate(context.fleet, paths, migration_reader=migration_reader, published=published)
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
    resolve(contexts[0].paths if contexts else Paths(root, package=package))
    switches = {scope: compose._switch_env(found, found) for scope, found in levels.items()}
    from .standalone.update_job import restart_notice_on
    builder.effects = {
        "restart_notice": restart_notice_on(host_jobs),
        "host_policy_path": os.path.abspath(policy),
        "fleet_manifests": {c.fleet.name: str(c.paths.fleet_yaml) for c in contexts},
        "fleet_sources": {c.fleet.name: {
            "fleet": {"path": str(c.paths.fleet_yaml), "sha256": source_digests[c.fleet.name]["fleet.yaml"]},
            "projects": {"path": str(c.paths.projects_yaml), "sha256": source_digests[c.fleet.name]["projects.yaml"]},
        } for c in contexts},
        "restart_bots": [f"{c.fleet.name}/{bot}" for c in contexts for bot in c.fleet.bots],
        # No update reads restart_bots: one that applies something restarts every
        # running bot, whatever changed, so the list is every declared bot (#2449).
        # Only a reviewed change of a team's settings leaves some of them running (`stays_up`).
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
    if accounts_after_start:
        builder.effects["accounts_after_start"] = accounts_after_start
    if update_intent is not None:
        builder.effects.update(update_intent=update_intent, restore_accounts=accounts,
                               restore_charters=charters, restore_levels=sorted(restore_levels))
    committed_trees = {}
    if edited_path is not None:
        builder.effects["authored_edit"] = str(edited_path)
        current = read_current_config(root, installation=package.installation, revision=package.source_revision)
    if edited_path is not None or published is not None:
        committed_trees = {row["target"]: row["state"]["files"] for row in current["owned_outputs"]
                           if row["state"]["kind"] == "tree"}
    managers_total = sum(len(c.fleet.manager_bots()) for c in contexts)
    managers_before = workers_before = 0
    with tempfile.TemporaryDirectory(prefix="claudlobby-render-") as temporary:
        scratch = Path(temporary)
        for index, context in enumerate(contexts):
            fleet, paths = context.fleet, context.paths
            bases = (managers_before, managers_total + workers_before)
            for bot in fleet.bots.values():
                delay = compose.bot_boot_delay_s(bot, fleet, paths, bases=bases)
                _bot(builder, context, bot, delay, levels[fleet.name], log, committed_trees=committed_trees,
                     published=published)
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
            provenance = compose.manifest_provenance(
                fleet, paths, declaration_digests=source_digests[fleet.name], include_git=published is None)
            builder.file(paths.runtime / "composed.json",
                         (json.dumps(provenance, sort_keys=True, indent=2) + "\n").encode())
        host = scratch / "host"
        # Host resources take no team; a computer with no team renders them alone.
        paths = contexts[0].paths if contexts else Paths(root, package=package)
        timers = compose.compose_host_timers(paths, output_dir=host, cascade=levels[None],
                                             host_settings=(host_jobs, prefix))
        paths.assert_writable(root / "runtime/_host/timers")
        _stage_timers(builder, timers, root / "runtime/_host/timers", committed_trees,
                      scope="host", resident_phases={host_unit_name(name, prefix=prefix): phase
                                                     for name, phase in RESIDENT_UNIT_PHASES.items()})
        for render in (compose.compose_host_bot_handles, compose.compose_host_mention_allowlist):
            result = render(paths, output_dir=host, manifests=guard_manifests)
            paths.assert_writable(root / "runtime/_host" / result.name)
            builder.file(root / "runtime/_host" / result.name, result.read_bytes())
    # Publishing channel access can create missing parents as well as the file.
    # Missing names have no inode to compare, so reject ambiguous casing too.
    if linked:
        missing = [Path(str(path).casefold()) for path in linked if not path.exists()]
        for targets in builder.effects["bot_paths"].values():
            for access in targets[1:]:
                if (any(links_into(path, Path(access)) for path in linked)
                        or any(Path(access.casefold()).is_relative_to(path) for path in missing)):
                    raise PlanError("linked declaration points into managed files")
    if update_intent == "settings":
        # Local voices can also live beside the declaration, outside the overlay directories.
        overlays = [d for c in contexts for d in
                    (c.paths.overlay_library, c.paths.legacy_overlay_voices, c.paths.overlay_templates)]
        authored = {path for path in builder.inputs if any(Path(path).is_relative_to(d) for d in overlays)}
        nested = {link for root in authored for link in builder.asset_links.get(root, ())}
        builder.effects["settings_sources"] = sorted(authored | nested | copied_voices)
    builder.account_settings = account_digest(builder, contexts)
    proof = settings_proof(builder, contexts, package, host_jobs, tier_order)
    builder.effects["settings_proof"] = proof
    account_policies.update({path: local_files.account(*held) for path, held in account_plugins.items()})
    if found := own_files(builder, contexts, package, account_policies):
        builder.effects["local_files"] = found
    if published is not None and (as_it_was or not rewritten):
        if any(item["path"] in builder.changes for pair in builder.effects["fleet_sources"].values()
               for item in pair.values()):
            raise PlanError("software updates cannot write declarations")
        if (read_current_config(root, installation=package.installation) != current
                or unnamed_team_files(root, manifests)):
            raise ConfigInputChanged("the selected publication or fleet scope changed during rendering")
        if published_review.get("restart_notice") is not builder.effects["restart_notice"]:
            raise ConfigInputChanged("published settings changed: restart notice")
        why, untold = refused_inputs(published_review, builder.effects, root, builder.account_settings)
        if why:
            raise ConfigInputChanged(f"cannot preserve published settings: {why}", needs_yes=untold)
        from .config_plan import channel_access_paths
        for access in channel_access_paths(builder.effects):
            if builder.inputs[access]["state"]["node"] != builder.changes[access].after:
                # Only what every render puts back: a rule that the team's file sets, or how the file is written.
                if _first_upgrade_source(current["revision"]):
                    from .config_evidence import version_advice
                    raise ConfigInputChanged(f"cannot preserve published settings: {local_files.begins(account=False)} "
                                             f"Channel access differs. {version_advice(current['revision'])}")
                raise ConfigInputChanged("cannot preserve published settings: " + local_files.why_refused(
                    local_files.Changes([access], [], []), root))
        compare_settings(published_review.get("settings"), proof, require_same=True, revision=current["revision"],
                         files=local_files.changes(published_review.get("local_files"), builder.effects.get("local_files")))
        builder.effects["published_review"] = published_review
    return builder
