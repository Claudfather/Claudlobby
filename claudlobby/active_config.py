"""Operational context from committed effective inputs, never pending edits.

The caller holds mutation_admission through an operation. This reader neither
admits a mutation nor treats consumer readiness as configuration authority.
Authoring/read-only declaration commands continue to use context.load_context.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from .activation_state import ActivationError
from .agent_cli import for_bot
from pathlib import Path
import re
import tempfile
from typing import NamedTuple

from .config_plan import RenderedConfiguration, PlanError, authored
from .context import BotNotFoundError, Context, resolve_paths
from .paths import Paths
from .standalone.resources import PackageResources, get_resources
from .standalone.installation import Installation


def _snapshot_path(root: Path) -> Path:
    root = Path(root)
    path = root / "state/config.json"
    if (not root.is_absolute() or root.resolve() != root
            or path.parent.resolve() != path.parent or path.is_symlink()):
        raise PlanError("effective configuration location is redirected")
    return path


def snapshot_context(root: Path, fleet: str, item: dict, *, bot: str | None,
                     package: PackageResources) -> Context:
    from .config import load_fleet_snapshot
    from yaml import YAMLError
    if (not isinstance(item, dict) or set(item) != {"manifest", "fleet", "projects"}
            or not isinstance(item["manifest"], str) or not isinstance(item["fleet"], str)
            or (item["projects"] is not None and not isinstance(item["projects"], str))):
        raise PlanError("effective configuration has invalid frozen inputs")
    manifest = Path(item["manifest"])
    if (not manifest.is_absolute() or manifest.name != "fleet.yaml"
            or ".." in manifest.parts or manifest.parent.resolve() != manifest.parent
            or manifest.is_relative_to(root / "state")
            or (manifest.is_relative_to(root) and "runtime" in manifest.relative_to(root).parts)
            or (package.installation is not None
                and manifest.is_relative_to(package.installation.directory))):
        raise PlanError("active fleet directory is redirected")
    try:
        config, defaults = load_fleet_snapshot(manifest, item["fleet"].encode(),
                                             item["projects"].encode() if item["projects"] is not None else None)
    except (ValueError, TypeError, AttributeError, KeyError, YAMLError) as exc:
        raise PlanError("effective configuration has invalid frozen inputs") from exc
    if config.name != fleet:
        raise PlanError("frozen configuration declares another fleet")
    if bot is not None and bot not in config.bots:
        raise BotNotFoundError(f"bot {bot!r} is not in the active fleet {fleet!r}")
    paths = Paths(root, package=package, fleet_dir=None if manifest.parent == root else manifest.parent)
    if paths.fleet_config_dir != manifest.parent:
        raise PlanError("active fleet directory is redirected")
    return Context(paths, config, defaults, bot)


def _redirected(folder: Path, folders: set[Path]) -> bool:
    """Does the disk lead this folder elsewhere? One look for each; ``folders`` keeps those it does not."""
    if folder not in folders and folder.resolve() == folder:
        folders.add(folder)
    return folder not in folders


def _validate_snapshot(snapshot: dict, installation: Installation, revision: str | None = None,
                       folders: set[Path] | None = None) -> dict[str, Context]:
    """Refuse a snapshot that is not this installation's own, whole and unredirected.

    All of it is calculation over the snapshot, but for the folders it names, none of which
    may lead elsewhere (``folders`` collects them for the caller), and the host's identity.
    ``read_current_config`` looks at just those again for a file it has seen pass.
    """
    folders = set() if folders is None else folders
    if (not isinstance(snapshot, dict) or set(snapshot) - {"supervision"} != {
            "schema", "data_root", "installation", "source", "revision", "fleets", "owned_outputs", "units", "identities", "fingerprint"}
            or type(snapshot["schema"]) is not int or snapshot["schema"] != 1
            or snapshot["data_root"] != str(installation.data_root)
            or snapshot["installation"] != str(installation.directory)
            or snapshot["source"] != str(installation.source)
            or not isinstance(snapshot["revision"], str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot["revision"])
            or (revision is not None and snapshot["revision"] != revision)):
        raise PlanError("effective configuration installation/source provenance differs")
    if snapshot["fingerprint"] != _fingerprint(snapshot):
        raise PlanError("effective configuration fingerprint differs")
    if "supervision" in snapshot:
        placement = snapshot["supervision"]
        if (not isinstance(placement, dict) or set(placement) != {"manager", "directory", "domain"}
                or placement["manager"] not in {"Linux", "Darwin"}
                or not isinstance(placement["directory"], str)
                or (placement["manager"] == "Linux" and placement["domain"] != "")
                or (placement["manager"] == "Darwin" and placement["domain"] not in {
                    f"gui/{os.getuid()}", f"user/{os.getuid()}"})):
            raise PlanError("effective native placement is invalid")
        directory = Path(placement["directory"])
        if (not directory.is_absolute() or _redirected(directory, folders)
                or directory.is_relative_to(installation.directory)
                or directory.is_relative_to(installation.data_root)):
            raise PlanError("effective native placement is redirected or overlaps managed data")
    # A computer started with no team commits an empty table of fleets.
    if not isinstance(snapshot["fleets"], dict):
        raise PlanError("effective configuration has no frozen fleet table")
    # The same parser used by declaration commands verifies every frozen fleet.
    package = PackageResources(installation.source / "library", installation.source / "library/voices",
                               installation.source / "templates", installation.source, installation.native,
                               installation.source / "claudlobby/system.yaml", "", snapshot["revision"], "",
                               installation)
    by_fleet = {}
    for name, item in snapshot["fleets"].items():
        if not isinstance(name, str) or not name:
            raise PlanError("effective configuration has an invalid fleet name")
        by_fleet[name] = snapshot_context(installation.data_root, name, item, bot=None, package=package)
    outputs = snapshot["owned_outputs"]
    if not isinstance(outputs, list):
        raise PlanError("effective configuration ownership is invalid")
    seen = set()
    by_path = {}
    host = installation.data_root / "runtime/_host"
    files, timers, shared = {host / "mention-allowlist", host / "bot-handles"}, {host / "timers"}, set()
    bot_dirs = {}
    access_files = set()
    private_homes = set()
    for context in by_fleet.values():
        paths = context.paths
        folders.add(paths.fleet_config_dir)  # snapshot_context has looked at it
        files.add(paths.runtime / "composed.json")
        timers.add(paths.runtime_fleet / "timers")
        if paths.shared_docs is not None:
            shared |= {paths.shared_docs / name for name in
                       ("planning/active", "planning/completed", "decisions", "knowledge", "runbooks")}
        for bot_id, bot in context.fleet.bots.items():
            bot_dirs[context.paths.bot_runtime(bot_id)] = (context.fleet, bot_id)
            hook = for_bot(bot).private_hook_file(context.paths, bot_id)
            if hook is not None:
                # Ensure a fresh private directory and its managed hook.
                # Never own its credentials, trust or session history.
                private_homes.add(hook.parent)
                access_files.add(hook)
            elif bot.telegram is not None and bot.telegram.handle:
                from .config import telegram_channel_rel
                access_files.add(Path.home() / telegram_channel_rel(bot.telegram.handle) / "access.json")
    for output in outputs:
        if (not isinstance(output, dict) or set(output) != {"target", "state"}
                or not isinstance(output["target"], str)
                or not Path(output["target"]).is_absolute() or output["target"] in seen
                or not _valid_output_state(output["state"])):
            raise PlanError("effective configuration ownership is invalid")
        seen.add(output["target"])
        target = Path(output["target"])
        by_path.setdefault(target, []).append(output["state"])
        if (".." in target.parts or _redirected(target.parent, folders)
                or target.is_relative_to(installation.directory)
                or (target in private_homes and output["state"] != {"kind": "directory", "mode": 0o700})
                or not _owned_output(target, output["state"]["kind"], files, timers, shared | private_homes,
                                     bot_dirs, access_files)):
            raise PlanError("effective configuration ownership escapes generated destinations")
    from .config_units import validate_git_units
    validate_git_units(snapshot["units"], installation)
    if snapshot["identities"] is not None:
        from .activation_identity import validate_current_identity_bindings
        try:
            validate_current_identity_bindings(installation.data_root, snapshot["identities"], contexts=by_fleet)
        except ActivationError as exc:
            raise PlanError(f"effective configuration identity bindings are invalid: {exc}") from exc
    for unit in snapshot["units"]:
        source = Path(unit["source"])
        context = by_fleet.get(unit["fleet"])
        if unit["scope"] == "host":
            directory, working = installation.data_root / "runtime/_host/timers", installation.data_root
        else:
            if context is None or (unit["bot"] is not None and unit["bot"] not in context.fleet.bots):
                raise PlanError("effective native unit has no declared fleet/bot")
            directory = (context.paths.bot_runtime(unit["bot"]) if unit["scope"] == "bot"
                         else context.paths.runtime_fleet / "timers")
            working = directory if unit["scope"] == "bot" else installation.data_root
            if unit["environment"].get("FLEET_ROOT") != str(context.paths.fleet_config_dir):
                raise PlanError("effective native unit has another fleet root")
        if source.parent != directory or unit["working_directory"] != str(working):
            raise PlanError("effective native unit escapes its declared owner")
        states = [state for state in by_path.get(source, ()) if state["kind"] == "file"]
        for folder in source.parents:
            for state in by_path.get(folder, ()):
                item = state["files"].get(str(source.relative_to(folder))) if state["kind"] == "tree" else None
                if item is not None:
                    states.append({"kind": "file", **item})
        if states != [{"kind": "file", "mode": unit["mode"], "sha256": unit["sha256"]}]:
            raise PlanError("effective native unit differs from its owned generated bytes")
    return by_fleet


def _owned_output(target: Path, kind: str, files: set[Path], timers: set[Path], shared: set[Path],
                  bot_dirs: dict, access_files: set[Path]) -> bool:
    """Ownership never covers bot-authored trees, secrets or the host state store.

    ``files`` and ``shared`` own exactly those paths, ``timers`` a folder and all below it.
    """
    above = (target, *target.parents)
    if target in files or not timers.isdisjoint(above) or (kind == "directory" and target in shared):
        return True
    if target in access_files:
        return kind == "file"
    for directory in above:
        if directory in bot_dirs:
            fleet, bot_id = bot_dirs[directory]
            relative = target.relative_to(directory)
            layout = for_bot(fleet.bots[bot_id])
            if not layout.claude_compat:
                if any(relative == Path(path).parent for path in layout.project_policy):
                    return kind == "directory"
                if str(relative) in {layout.instructions, *layout.project_policy}:
                    return kind == "file"
                if relative.is_relative_to(layout.skills):
                    return kind in {"file", "directory", "tree"}
                if relative.parts and relative.parts[0] in {".claude", "CLAUDE.md", ".mcp.json"}:
                    return False
            if kind == "directory" and str(relative) in {
                    ".", ".claude", ".cli", ".cli/bin", "memory", "projects", "data", "data/events", "logs", "mounts"}:
                return True  # Ensure these directories; never own their children.
            if str(relative) in {"CLAUDE.md", ".mcp.json", "bot.conf", ".gitconfig",
                    ".gitconfig-github-app-id", ".claude/settings.local.json", ".cli/bin/claudlobby",
                    f"{fleet.service_prefix}.{bot_id}.service", f"{fleet.service_prefix}.{bot_id}.plist"}:
                return True
            if relative.parts and relative.parts[0] in {"tools", "mounts"}:
                return True
            if relative.is_relative_to(".claude/skills"):
                return True
    return False


def _valid_output_state(state) -> bool:
    if not isinstance(state, dict):
        return False
    kind = state.get("kind")
    fields = {"absent": {"kind"}, "directory": {"kind", "mode"},
              "file": {"kind", "mode", "sha256"}, "symlink": {"kind", "target"},
              "tree": {"kind", "mode", "files"}}
    if kind not in fields or set(state) != fields[kind]:
        return False
    if kind == "symlink":
        return isinstance(state["target"], str) and bool(state["target"])
    if kind != "absent" and (type(state["mode"]) is not int or state["mode"] & ~0o777):
        return False
    if kind == "file":
        return isinstance(state["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", state["sha256"]) is not None
    if kind == "tree":
        if not isinstance(state["files"], dict):
            return False
        for name, item in state["files"].items():
            path = Path(name) if isinstance(name, str) else None
            if (path is None or not name or name == "."
                    or path.is_absolute() or ".." in path.parts
                    or str(path) != name or "\\" in name
                    or not isinstance(item, dict) or set(item) != {"mode", "sha256"}
                    or not _valid_output_state({"kind": "file", **item})):
                return False
    return True


def _fingerprint(snapshot: dict) -> str:
    content = {key: value for key, value in snapshot.items() if key != "fingerprint"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot_from_plan(plan: RenderedConfiguration, installation: Installation, revision: str, *,
                       identities: dict | None = None, supervision: dict | None = None) -> dict:
    """Freeze effective inputs and output ownership, independent of startup progress."""
    if plan.data_root != installation.data_root or getattr(plan, "revision", revision) != revision:
        raise PlanError("configuration plan belongs to another data root")
    sources = plan.effects.get("fleet_sources")
    if not isinstance(sources, dict) or set(sources) != set(plan.fleets):
        raise PlanError("active plan has no complete frozen fleet configuration")
    fleets = {}
    for name in plan.fleets:
        item = sources[name]
        if not isinstance(item, dict) or set(item) != {"fleet", "projects"}:
            raise PlanError("active fleet source fields are incomplete")
        manifest, content = plan.frozen_input(item["fleet"], required=True)
        projects, project_content = plan.frozen_input(item["projects"])
        if (projects != manifest.parent / "projects.yaml"
                or plan.effects.get("fleet_manifests", {}).get(name) != str(manifest)):
            raise PlanError("active configuration source locations disagree")
        fleets[name] = {"manifest": str(manifest), "fleet": content.decode(),
                        "projects": project_content.decode() if project_content is not None else None}
    snapshot = {"schema": 1, "data_root": str(installation.data_root),
                "installation": str(installation.directory), "source": str(installation.source),
                "revision": revision, "fleets": fleets,
                "units": plan.effects.get("units", []),
                "identities": identities,
                "owned_outputs": [{"target": change.target, "state": change.after} for change in plan.changes
                                  if change.target not in authored(plan.effects)]}
    if supervision is not None:
        snapshot["supervision"] = supervision
    # Detach mutable plan dictionaries before returning the committed document.
    snapshot = json.loads(json.dumps(snapshot))
    snapshot["fingerprint"] = _fingerprint(snapshot)
    _validate_snapshot(snapshot, installation, revision)
    return snapshot


def publish_current_config(snapshot: dict, *, installation: Installation,
                           expected_previous: str | None,
                           before_replace: Callable[[], None] | None = None) -> None:
    """Atomically commit once before starting consumers; caller owns the update lock.

    Repeating an identical commit is a no-op. This writes no startup status and
    does not admit an update. An optional caller check runs only just before
    replacing the effective snapshot.
    """
    _validate_snapshot(snapshot, installation)
    path = _snapshot_path(installation.data_root)
    content = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    _snapshot_path(installation.data_root)
    if path.exists():
        previous = read_current_config(installation.data_root, installation=installation)
        if previous["fingerprint"] == snapshot["fingerprint"]:
            return
        if previous["fingerprint"] != expected_previous:
            raise PlanError("effective configuration changed before commit")
    elif expected_previous is not None:
        raise PlanError("previous effective configuration is missing")
    fd, name = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def config_absent(root: Path) -> bool:
    """Whether no committed configuration is there at all, for a reader that ``read_current_config``
    refused: a computer nothing was committed on, not one whose configuration cannot be read."""
    try:
        os.lstat(_snapshot_path(root))
    except FileNotFoundError:
        return True
    except (PlanError, OSError, ValueError):
        pass
    return False


class NothingCommitted(PlanError):
    """There is no committed configuration at all: no team of this installation has started yet."""


class _Passed(NamedTuple):
    """One committed file this process saw pass its check, and what the check asked the computer."""
    file: tuple  # the hash of its bytes, the installation, the home folder
    folders: frozenset[Path]
    origins: tuple[str, ...]  # the folders on this computer that projects come from
    host_uid: str | None

    def still(self) -> bool:
        """The computer still gives the answers that passed: asked again on every read."""
        try:
            if any(_redirected(folder, set()) for folder in self.folders):
                return False
            from .config import _parse_projects
            _parse_projects([{"name": f"p{n}", "origin": {"local": origin}} for n, origin in enumerate(self.origins)], "")
            if self.host_uid is None:
                return True
            from .operation_context import _host_uid
            return _host_uid(self.file[1].data_root) == self.host_uid
        except (OSError, ValueError, RuntimeError):
            return False  # the whole check says which answer is missing


#: The last file that passed. Nothing a caller gets is kept here, so nobody can change it for another.
_passed: _Passed | None = None


def _read_published(root: Path, installation: Installation, revision: str | None,
                    max_bytes: int | None, *, whole: bool) -> tuple[dict, dict[str, Context] | None]:
    """The committed snapshot, read anew for each caller, and the contexts a whole check parses.

    One command reads it several times. The check is calculation over the file's bytes, but for
    what it asks the computer, so the same bytes that passed once pass again while those answers
    hold (``_Passed.still``). Anything else goes through the whole check, which says what is wrong.
    """
    global _passed
    if Path(root) != installation.data_root:
        raise PlanError("effective configuration belongs to another data root")
    try:
        path = _snapshot_path(root)
        if max_bytes is None:
            raw = path.read_bytes()
        else:
            from .supervision_inventory import read_bounded_regular
            _, raw = read_bounded_regular(path, max_bytes)
        snapshot = json.loads(raw)
        file, passed = (hashlib.sha256(raw).digest(), installation, os.path.expanduser("~")), _passed
        if (not whole and passed is not None and passed.file == file
                and revision in (None, snapshot.get("revision")) and passed.still()):
            return snapshot, None
        folders = set()
        contexts = _validate_snapshot(snapshot, installation, revision, folders)
        origins = tuple(project.local for context in contexts.values() for bot in context.fleet.bots.values()
                        for project in bot.projects if project.local is not None)
        identities = snapshot.get("identities") or {}
        _passed = _Passed(file, frozenset(folders), origins, identities.get("host_uid"))
        return snapshot, contexts
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, PlanError):
            raise
        raise (NothingCommitted if config_absent(root) else PlanError)(
            "effective configuration is missing or invalid") from exc


def read_current_config(root: Path, *, installation: Installation, revision: str | None = None,
                        max_bytes: int | None = None) -> dict:
    """Read only committed effective inputs; never repair from authored sources."""
    return _read_published(root, installation, revision, max_bytes, whole=False)[0]


def read_current_snapshot(root: Path, *, installation: Installation, revision: str | None = None,
                          max_bytes: int | None = None) -> tuple[dict, dict[str, Context]]:
    """Return the contexts already parsed while validating this one publication."""
    return _read_published(root, installation, revision, max_bytes, whole=True)


@dataclass(frozen=True)
class RuntimeReadStamp:
    """Observed current provenance, never mutation or viewer authority."""
    kind: str
    selection: dict | None = None
    source_revision: str | None = None
    config_fingerprint: str | None = None

    @classmethod
    def from_snapshot(cls, snapshot: dict):
        """Stamp the generation already validated by read_current_config."""
        return cls("git", source_revision=snapshot["revision"],
                   config_fingerprint=snapshot["fingerprint"])

    @property
    def release_id(self):
        return self.selection["release_id"] if self.selection is not None else None

    @property
    def provenance(self):
        return ({"source_revision": self.source_revision, "config_fingerprint": self.config_fingerprint}
                if self.kind == "git" else {})

    @property
    def cursor_scope(self):
        if self.kind == "git":
            return self.provenance
        return {key: self.selection[key] for key in ("release_id", "activation_id", "plan_id")}

    def check(self, root, *, package, message="current runtime changed during read", max_bytes=None):
        from .command_result import selection_read_conflict
        try:
            options = {} if max_bytes is None else {"max_bytes": max_bytes}
            same = runtime_read_stamp(root, package=package, **options) == self
        except (PlanError, OSError):
            same = False
        if not same:
            failure = selection_read_conflict(message, release_id=self.release_id)
            failure.data.update(self.provenance)
            raise failure


def runtime_read_stamp(root: Path, *, package: PackageResources | None = None,
                       max_bytes: int | None = None) -> RuntimeReadStamp | None:
    """Read only config.json for Git; legacy selection remains migration-only."""
    package = package if package is not None else get_resources()
    if package.installation is not None:
        if not package.source_revision:
            raise PlanError("current Git runtime revision is unavailable")
        snapshot = read_current_config(root, installation=package.installation, revision=package.source_revision,
                                       max_bytes=max_bytes)
        return RuntimeReadStamp.from_snapshot(snapshot)
    raise PlanError("operational reads require a managed Git installation")


def context_from_plan(plan: RenderedConfiguration, fleet: str, *, bot: str | None = None,
                      package: PackageResources) -> Context:
    """Use the shared FleetConfig parser over exact content-addressed inputs."""
    from .config import load_fleet_snapshot
    sources = plan.effects.get("fleet_sources")
    if not isinstance(sources, dict) or set(sources) != set(plan.fleets) or fleet not in sources:
        raise PlanError("active plan has no complete frozen fleet configuration")
    item = sources[fleet]
    if not isinstance(item, dict) or set(item) != {"fleet", "projects"}:
        raise PlanError("active fleet source fields are incomplete")
    manifest, content = plan.frozen_input(item["fleet"], required=True)
    projects, project_content = plan.frozen_input(item["projects"])
    if (manifest.name != "fleet.yaml" or projects != manifest.parent / "projects.yaml"
            or plan.effects.get("fleet_manifests", {}).get(fleet) != str(manifest)):
        raise PlanError("active configuration source locations disagree")
    config, defaults = load_fleet_snapshot(manifest, content, project_content)
    if config.name != fleet:
        raise PlanError("frozen configuration declares another fleet")
    if bot is not None and bot not in config.bots:
        raise BotNotFoundError(f"bot {bot!r} is not in the active fleet {fleet!r}")
    fleet_dir = None if manifest.parent == plan.data_root else manifest.parent
    if fleet_dir is not None:
        try:
            if fleet_dir.resolve() != fleet_dir:
                raise PlanError("active fleet directory is redirected")
        except (OSError, RuntimeError) as exc:
            raise PlanError("cannot resolve active fleet directory") from exc
    paths = Paths(plan.data_root, package=package, fleet_dir=fleet_dir)
    if paths.fleet_config_dir != manifest.parent:
        raise PlanError("active fleet directory is redirected")
    return Context(paths, config, defaults, bot)


def load_active_context(root: Path, fleet: str | None, *, bot: str | None = None,
                        package: PackageResources | None = None) -> Context:
    """Load recorded active scope; runtime availability remains unobserved."""
    package = package if package is not None else get_resources()
    if package.installation is None:
        raise PlanError("operational context requires a managed Git installation")
    if package.source_revision is None:
        raise PlanError("executing Git source revision is unavailable")
    snapshot = read_current_config(root, installation=package.installation, revision=package.source_revision)
    if fleet is None:
        if len(snapshot["fleets"]) != 1:
            raise PlanError("select --fleet from the active fleets")
        fleet = next(iter(snapshot["fleets"]))
    if fleet not in snapshot["fleets"]:
        raise PlanError("effective configuration has no selected frozen fleet")
    return snapshot_context(root, fleet, snapshot["fleets"][fleet], bot=bot, package=package)


def resolve_active_context(*, root: Path | None = None, fleet: str | None = None,
                           bot: str | None = None,
                           package: PackageResources | None = None) -> Context:
    """Discover the host only; fleet location comes from the activated plan."""
    paths = resolve_paths(root=root, package=package)
    return load_active_context(paths.root, fleet, bot=bot, package=paths.package)
