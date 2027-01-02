"""Frozen Git configuration and strict read-only historical plan evidence.

Renderers retain exact inputs, destinations and bytes for the current updater.
Historical plans can be inspected but never created or admitted for deployment.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

from .standalone.installation import mount_destination
from .runtime_versions import CONFIG_PLAN_VERSION

# Pin each ancestor without requiring permission to list it.
if sys.platform == "darwin":
    # Some Python builds omit O_SEARCH. Darwin's sys/fcntl.h defines it as O_EXEC | O_DIRECTORY.
    _DIR_ACCESS = getattr(os, "O_SEARCH", 0x40000000 | os.O_DIRECTORY)
else:
    _DIR_ACCESS = getattr(os, "O_PATH", os.O_RDONLY)


class PlanError(ValueError):
    """Incomplete, stale or changed configuration proposal."""


class ConfigInputChanged(PlanError):
    """An observed input or publication destination differs from its frozen state; ``path`` names it. ``needs_yes``: a
    person can take it as it is, at a terminal."""

    def __init__(self, message, path=None, needs_yes=False):
        super().__init__(message)
        self.path, self.needs_yes = path, needs_yes


class AccountOverride(ConfigInputChanged):
    """A launch input can redirect Claude to a different account before startup."""


class LevelUnopened(PlanError):
    """A `.env` file that a bot reads as it starts is there and cannot be opened."""

    def __init__(self, path, why):
        super().__init__(f"{path} cannot be opened ({why}), and a bot that reads it cannot start until it can: "
                         "make it readable again")


def _json(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _absolute(path: Path) -> Path:
    # Preserve the spelling so a changed parent symlink is visible in state.
    return Path(os.path.abspath(path))


def channel_access_paths(effects):
    """Only channel access is merged from a prior output. A native hook is output only."""
    return {path for paths in effects["bot_paths"].values() for path in paths[1:]
            if Path(path).name == "access.json"}


def check_launch_overrides(values):
    """A restore has one approved account, command and plugin selection."""
    from .dotenv import ACCOUNT_SELECTORS

    for key in ACCOUNT_SELECTORS:
        if key in values:
            raise AccountOverride(f"remove the {key} override before updating and use the fleet settings")
    for key in ("CLAUDE_FLAGS", "FLEET_MISSION_FILE",
                "FLEET_PLUGINS_REQUIRED", "FLEET_PLUGIN_STARTUP_POLICY"):
        if key in values:
            raise ConfigInputChanged(f"remove the {key} override before updating and use the fleet settings")


@dataclass(frozen=True)
class InputAsset:
    """One selected file in memory only. Its origin determines mode policy."""
    content: bytes
    mode: int
    resolved: Path


@dataclass
class _AssetCapture:
    directory: bool
    files: dict[str, InputAsset] = field(default_factory=dict)
    links: list[tuple[Path, dict]] = field(default_factory=list)


#: The file that the macOS Finder writes into any folder somebody opens.
FINDER = ".DS_Store"


def _the_finders(name: str, node: dict) -> bool:
    return name == FINDER and node["kind"] == "file"


def path_state(path: Path, *, source: bool = False,
               capture: _AssetCapture | None = None) -> dict:
    """Fingerprint content/links, not volatile timestamps or secret values.

    Sources include linked content; generated destinations record the link
    itself, never traverse it as an output directory. A directory is an owned
    artifact tree only when the caller explicitly records that directory.
    """
    path = _absolute(path)

    def visit(node: Path, ancestors: frozenset[Path], name: str) -> dict:
        try:
            info = node.lstat()
        except FileNotFoundError:
            if capture is not None:
                raise ConfigInputChanged(f"selected asset is missing: {node}")
            return {"kind": "absent"}
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            state = {"kind": "symlink", "target": os.readlink(node)}
            if source:
                target = node.resolve()
                if capture is not None and target != (node.parent / state["target"]).resolve():
                    raise ConfigInputChanged(f"selected asset link changed during capture: {node}")
                if target in ancestors:
                    raise PlanError(f"cyclic source link: {node}")
                state["content"] = visit(target, ancestors | {target}, name)
                if node == path:
                    state["resolved"] = str(target)
                elif capture is not None:
                    # The installed predecessor compares directory nodes exactly.
                    # Share the same full input a direct selection would record.
                    capture.links.append((node, {"resolved": str(target), "node": state}))
            return state
        if capture is not None and not name and capture.directory != stat.S_ISDIR(info.st_mode):
            raise ConfigInputChanged(f"selected asset changed type: {node}")
        if stat.S_ISREG(info.st_mode):
            if capture is None:
                content = node.read_bytes()
            else:
                # The resolved origin determines mode policy. Never follow a
                # redirected ancestor between resolution and the file read.
                with ExitStack() as stack:
                    parent = None
                    for part in node.parent.parts:
                        parent = os.open(part, _DIR_ACCESS | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                        stack.callback(os.close, parent)
                    fd = os.open(node.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    stack.callback(os.close, fd)
                    opened = os.fstat(fd)
                    if not os.path.samestat(info, opened) or info.st_mode != opened.st_mode:
                        raise ConfigInputChanged(f"selected asset changed during capture: {node}")
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        content = stream.read()
                capture.files[name] = InputAsset(content, mode & 0o777, node)
            return {"kind": "file", "mode": mode, "sha256": _digest(content)}
        if stat.S_ISDIR(info.st_mode):
            parents = ancestors | {node.resolve()}
            entries = {child.name: visit(child, parents, os.path.join(name, child.name) if capture is not None else "")
                       for child in sorted(node.iterdir())}
            for entry, state in entries.items():
                if capture is not None and _the_finders(entry, state):
                    del capture.files[os.path.join(name, entry)]  # No bot gets it with a skill (same_input).
            return {"kind": "directory", "mode": mode, "entries": entries}
        raise PlanError(f"unsupported configuration input/output: {node}")

    try:
        if capture is not None:
            path = path.parent.resolve() / path.name
        root = visit(path, frozenset(), "")
        # Keep the existing top-level field, using the target we actually read.
        resolved = root.pop("resolved", None) or str(path if capture is not None else path.resolve())
        return {"resolved": resolved, "node": root}
    except (OSError, RuntimeError) as exc:
        raise PlanError(f"cannot inspect configuration path {path}: {exc}") from exc


def same_input(one: dict | None, other: dict | None) -> bool:
    """Whether two looks at an authored input saw the same. The Finder's file counts on neither side. ``path_state``
    still records it, because a running job can compare what another version of Claudlobby recorded."""
    def told(value, name=None):
        if not isinstance(value, dict):
            return value
        return {key: told(child, key) for key, child in value.items()
                if not (name == "entries" and _the_finders(key, child))}
    return told(one) == told(other)


def authored(effects: dict) -> set[str]:
    """The settings files that a publication writes: the one a person changed with a reviewed edit, and each that the
    update itself rewrites (``connector_conversion``). They stay the person's, so no update owns or removes them."""
    return {*filter(None, [effects.get("authored_edit")]), *effects.get("rewritten", ())}


@dataclass(frozen=True)
class ConfigChange:
    target: str
    before: dict
    after: dict


class _FrozenConfiguration:
    """Verified retained bytes and inputs, independent of deployment identity."""

    def content(self, change: ConfigChange) -> bytes:
        if change.after.get("kind") != "file":
            raise PlanError("only a file change has staged bytes")
        return self.blob(change.after["sha256"])

    def blob(self, digest: str) -> bytes:
        """Read one verified staged file, including a file in an owned tree."""
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise PlanError("invalid staged content digest")
        content_path = self.directory / "files" / digest
        if (not content_path.is_file() or content_path.is_symlink()
                or content_path.parent.is_symlink() or content_path.resolve() != content_path):
            raise PlanError(f"missing staged content: {digest}")
        data = content_path.read_bytes()
        if _digest(data) != digest:
            raise PlanError(f"changed staged content: {digest}")
        return data

    def frozen_input(self, item: dict, *, required: bool = False) -> tuple[Path, bytes | None]:
        """Read retained input bytes, proving the original source fingerprint."""
        if (not isinstance(item, dict) or set(item) != {"path", "sha256"}
                or not isinstance(item["path"], str)):
            raise PlanError("active configuration lacks a frozen source")
        path = Path(item["path"])
        if not path.is_absolute() or str(path) not in self.inputs:
            raise PlanError("frozen source is not a reviewed input")
        recorded = self.inputs[str(path)]
        if recorded["follow_links"] is not True:
            raise PlanError("frozen configuration source did not bind linked content")
        node = recorded["state"]["node"]
        while node["kind"] == "symlink":
            node = node["content"]
        digest = item["sha256"]
        if isinstance(self, RenderedConfiguration) and "published_review" in self.effects:
            # The disk state is a freshness witness, never the source of these bytes.
            # Only the declarations of this verified publication may use retained blobs.
            sources = self.effects["fleet_sources"]
            linked = recorded["state"]["node"]["kind"] == "symlink"
            if (self.effects["published_review"]["settings"]["declarations"] != _digest(_json(sources))
                    or not any(item in pair.values() for pair in sources.values())
                    or not linked and recorded["state"]["resolved"] != str(path)
                    or linked and (node["kind"] not in {"absent", "file"} or node.get("sha256") != digest)
                    or "authored_edit" in self.effects or any(row.target == str(path) for row in self.changes)):
                raise PlanError("unbound or writable published declaration")
            return path, None if digest is None and not required else self.blob(digest)
        if isinstance(self, RenderedConfiguration) and str(path) in authored(self.effects):
            change = next((change for change in self.changes if change.target == str(path)), None)
            if (change is None or change.before != recorded["state"]
                    or node["kind"] != "file" or change.after.get("sha256") != digest):
                raise PlanError("staged declaration differs from its reviewed input")
            return path, self.content(change)
        if digest is None and not required and node["kind"] == "absent":
            return path, None
        if node["kind"] != "file" or digest != node["sha256"]:
            raise PlanError("frozen source differs from its reviewed input")
        return path, self.blob(digest)

    def check_inputs(self) -> None:
        """Recheck authored inputs and generated destinations without code identity.

        The Git updater separately binds the exact source revision. Sharing this
        check keeps composition/publication independent of release packaging.

        A render from before `effects["switches"]` listed its `.env` files too. They are passed
        over: a key may change at any moment, and such a render is continued only once it is
        approved (an earlier one is always made again, see `git_update.unconsented_candidate`).
        """
        for path, recorded in self.inputs.items():
            if "switches" not in self.effects and Path(path).name == ".env":
                continue
            if not same_input(path_state(Path(path), source=recorded["follow_links"]), recorded["state"]):
                raise ConfigInputChanged(f"configuration input changed: {path}", path)
        for level in self.effects.get("restore_levels", ()):
            from .dotenv import assignment_names

            try:
                check_launch_overrides(assignment_names(Path(level)))
            except (OSError, UnicodeError) as exc:
                raise ConfigInputChanged("cannot verify launch overrides in an environment file", level) from exc
        for source, destination in self.effects.get("mount_sources", {}).items():
            if destination is None and self.effects.get("update_intent"):
                raise ConfigInputChanged(
                    f"cannot verify mount destination before updating: {source}. Put it right, or take the mount out of the "
                    "team's file. Then run claudlobby config apply", source)
            if mount_destination(Path(source)) != destination:
                raise ConfigInputChanged("mount destination changed", source)
        for change in self.changes:
            if path_state(Path(change.target)) != change.before:
                raise ConfigInputChanged(f"generated destination changed: {change.target}", change.target)


@dataclass(frozen=True)
class ConfigPlan(_FrozenConfiguration):
    """Read-only archived sealed-plan evidence; never an executable proposal."""

    directory: Path
    data_root: Path
    release_id: str
    release_seal: str
    fleets: tuple[str, ...]
    inputs: dict[str, dict]
    changes: tuple[ConfigChange, ...]
    effects: dict

    def payload(self) -> dict:
        return {"schema": CONFIG_PLAN_VERSION, "data_root": str(self.data_root),
                "release_id": self.release_id, "release_seal": self.release_seal,
                "fleets": list(self.fleets), "inputs": self.inputs,
                "changes": [asdict(change) for change in self.changes],
                "effects": self.effects}

    @property
    def plan_id(self) -> str:
        return "p-" + _digest(_json(self.payload()))


@dataclass(frozen=True)
class RenderedConfiguration(_FrozenConfiguration):
    """The one pending render, retained only for its current update operation."""

    directory: Path
    data_root: Path
    revision: str
    fleets: tuple[str, ...]
    inputs: dict[str, dict]
    changes: tuple[ConfigChange, ...]
    effects: dict

    def payload(self) -> dict:
        return {"schema": 1, "data_root": str(self.data_root), "revision": self.revision,
                "fleets": list(self.fleets), "inputs": self.inputs,
                "changes": [asdict(change) for change in self.changes], "effects": self.effects}

    @property
    def fingerprint(self) -> str:
        return _digest(_json(self.payload()))

    def check_fresh(self) -> None:
        """Check this Git operation's inputs and destinations before publication."""
        self.check_inputs()


class ConfigPlanBuilder:
    """Accumulate one reviewed rendering; never write its target paths.

    The compositor remains responsible for ownership checks and desired bytes.
    Inputs are captured before rendering and rechecked on freezing. Directories
    may be replaced only when a renderer explicitly owns their entire content.
    """

    def __init__(self, data_root: Path, fleets: tuple[str, ...] = (), *, effects: dict):
        self.root = _absolute(data_root).resolve()
        self.fleets = tuple(sorted(fleets))
        self.effects = effects
        self.inputs: dict[str, dict] = {}
        self.asset_links: dict[str, set[str]] = {}
        self.changes: dict[str, ConfigChange] = {}
        self.contents: dict[str, bytes] = {}
        self.account_settings: str | None = None  # `config_evidence.account_digest`, once the teams are rendered

    def input(self, path: Path, *, follow_links: bool = True,
              capture: _AssetCapture | None = None) -> None:
        self._record_input(path, follow_links, path_state(path, source=follow_links, capture=capture))
        if capture is not None:
            for link, state in capture.links:
                self._record_input(link, True, state)

    def _record_input(self, path: Path, follow_links: bool, observed: dict) -> None:
        target = str(_absolute(path))
        state = {"follow_links": follow_links, "state": observed}
        if target in self.inputs and not same_input(self.inputs[target], state):
            raise ConfigInputChanged(f"input changed during rendering: {target}")
        self.inputs[target] = state

    def input_assets(self, path: Path) -> dict[str, InputAsset]:
        """Use the same walk for the fingerprint and files, retaining logical link names."""
        capture = _AssetCapture(directory=True)
        self.input(path, capture=capture)
        # Preserve the selecting directory even when a link was read outside it.
        self.asset_links[str(_absolute(path))] = {str(link) for link, _ in capture.links}
        return capture.files

    def input_asset(self, path: Path) -> InputAsset:
        """Capture one selected file, including the mode of a linked target."""
        capture = _AssetCapture(directory=False)
        self.input(path, capture=capture)
        return capture.files[""]

    def input_snapshot(self, path: Path, *, retain: bool = True) -> tuple[bytes | None, str | None]:
        """Retain and return the exact authored bytes used by staged rendering.

        Its fingerprint remains a freshness gate before publication; its frozen
        bytes remain authoritative after publication, while authoring continues.
        """
        self.input(path)
        recorded = self.inputs[str(_absolute(path))]["state"]["node"]
        while recorded["kind"] == "symlink":
            recorded = recorded["content"]
        if recorded["kind"] == "absent":
            return None, None
        if recorded["kind"] != "file":
            raise PlanError("runtime configuration source must be a file")
        content = path.read_bytes()
        digest = _digest(content)
        if digest != recorded["sha256"]:
            raise ConfigInputChanged(f"configuration input changed while freezing: {path}")
        if retain:
            self.contents[digest] = content
        return content, digest

    def published_input(self, path: Path, text: str | None) -> tuple[bytes | None, str | None]:
        """Keep a published source separate from the observation of any pending edit."""
        state = self.inputs[str(path)]["state"]
        if state["node"]["kind"] == "symlink":
            # Never substitute published bytes across a linked edit. The retained observation
            # covers the link, resolution and content for every later freshness check.
            data, digest = self.input_snapshot(path)
            if data != (None if text is None else text.encode()):
                raise ConfigInputChanged("linked declaration differs from its publication", str(path))
            return data, digest
        if state["resolved"] != str(path) or state["node"]["kind"] not in {"file", "absent"}:
            raise PlanError("published declaration path changed")
        if text is None:
            return None, None
        content = text.encode()
        digest = _digest(content)
        self.contents[digest] = content
        return content, digest

    def edit_declaration(self, path: Path, original: bytes, content: bytes) -> str:
        """Stage one reviewed manifest edit with the other publication bytes."""
        recorded = self.inputs[str(_absolute(path))]["state"]
        node = recorded["node"]
        if node["kind"] != "file" or node["sha256"] != _digest(original):
            raise ConfigInputChanged("the reviewed declaration changed during rendering")
        self.file(path, content, mode=node["mode"])
        change = self.changes[str(path)]
        if change.before != recorded:
            raise ConfigInputChanged("the reviewed declaration changed during rendering")
        return change.after["sha256"]

    def input_content(self, path: Path) -> str | None:
        """Retain one optional authored file and return its content digest."""
        return self.input_snapshot(path)[1]

    def _add(self, target: Path, after: dict) -> None:
        target = _absolute(target)
        key = str(target)
        previous = self.changes.get(key)
        if previous is not None:
            if previous.after != after:
                raise PlanError(f"two renderers disagree about {target}")
            return
        for existing in self.changes.values():
            other = Path(existing.target)
            if ((target.is_relative_to(other) and existing.after["kind"] != "directory")
                    or (other.is_relative_to(target) and after["kind"] != "directory")):
                raise PlanError(f"overlapping configuration outputs: {target} and {other}")
        self.changes[key] = ConfigChange(key, path_state(target), after)

    def file(self, target: Path, content: bytes, *, mode: int = 0o644) -> None:
        if not isinstance(content, bytes) or type(mode) is not int or mode & ~0o777:
            raise PlanError("file proposal needs bytes and ordinary permission bits")
        digest = _digest(content)
        self.contents[digest] = content
        self._add(target, {"kind": "file", "sha256": digest, "mode": mode})

    def symlink(self, target: Path, source: Path) -> None:
        self._add(target, {"kind": "symlink", "target": str(_absolute(source))})

    def mount(self, target: Path, source: Path) -> None:
        source = _absolute(source)
        self.symlink(target, source)
        sources = self.effects.setdefault("mount_sources", {})
        if str(source) not in sources:
            sources[str(source)] = mount_destination(source)

    def tree(self, target: Path, files: dict[str, tuple[bytes, int]]) -> None:
        """Replace one compositor-owned tree, including removing stale entries.

        Skills are frozen bytes here, not links into mutable authoring overlays.
        Mutable bot data and projects must never be supplied as owned trees.
        """
        entries = {}
        for name, (content, mode) in sorted(files.items()):
            relative = Path(name)
            if (not name or name == "." or relative.is_absolute() or str(relative) != name
                    or ".." in relative.parts or "\\" in name
                    or not isinstance(content, bytes) or type(mode) is not int
                    or mode & ~0o777):
                raise PlanError(f"invalid staged tree file: {name!r}")
            for other in entries:
                if relative.is_relative_to(other) or Path(other).is_relative_to(relative):
                    raise PlanError(f"overlapping staged tree files: {name!r}")
            digest = _digest(content)
            self.contents[digest] = content
            entries[name] = {"sha256": digest, "mode": mode}
        self._add(target, {"kind": "tree", "files": entries, "mode": 0o755})

    def remove(self, target: Path) -> None:
        self._add(target, {"kind": "absent"})

    def directory(self, target: Path, *, private: bool = False) -> None:
        """Ensure a directory without owning/removing its mutable children."""
        target = _absolute(target)
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise PlanError(f"generated directory is redirected or not a directory: {target}")
        if not target.exists():
            self._add(target, {"kind": "directory", "mode": 0o700 if private else 0o755})
        elif private and (target.stat().st_uid != os.getuid() or target.stat().st_mode & 0o077):
            raise PlanError(f"expected a private directory owned by the current user: {target}")

    def freeze(self, revision: str) -> RenderedConfiguration:
        """Freeze this operation's render without a permanent plan/release store.

        Caller holds the current update lock and clears only owned scratch: a
        completed operation's render before preparing a different operation,
        or an unfinalized operation's candidate render that nothing consented
        to before rendering it again (`update_entry._retire_unconsented_render`).
        Otherwise existing pending bytes are immutable; a repeated render never
        replaces them.
        """
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            raise PlanError("render needs an exact Git revision")
        directory = self.root / "state/update-work/render"
        if directory.resolve() != directory:
            raise PlanError("pending render is redirected")
        for change in self.changes.values():
            destination = Path(change.target).parent.resolve() / Path(change.target).name
            state = self.root / "state"
            if destination.is_relative_to(state) or state.is_relative_to(destination):
                raise PlanError("generated output overlaps persistent state")
        rendered = RenderedConfiguration(directory, self.root, revision, self.fleets,
                                         self.inputs, tuple(self.changes[key] for key in sorted(self.changes)),
                                         self.effects)
        rendered.check_inputs()
        if directory.exists():
            return read_rendered(self.root, rendered.fingerprint)
        directory.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".render-", dir=directory.parent))
        try:
            (temporary / "files").mkdir(mode=0o700)
            for digest, content in self.contents.items():
                _write(temporary / "files" / digest, content)
            _write(temporary / "render.json", _json(rendered.payload()))
            _sync(temporary / "files")
            _sync(temporary)
            os.rename(temporary, directory)
            _sync(directory.parent)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return read_rendered(self.root, rendered.fingerprint)


def _write(path: Path, content: bytes) -> None:
    with path.open("xb") as stream:
        os.chmod(path, 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _sync(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_plan(data_root: Path, plan_id: str) -> ConfigPlan:
    if not re.fullmatch(r"p-[0-9a-f]{64}", plan_id):
        raise PlanError("invalid configuration plan ID")
    root = _absolute(data_root).resolve()
    directory = root / "state" / "config-plans" / plan_id
    if directory.resolve() != directory:
        raise PlanError("configuration plan is redirected")
    try:
        payload = json.loads((directory / "plan.json").read_bytes())
        if payload["schema"] != CONFIG_PLAN_VERSION or payload["data_root"] != str(root):
            raise PlanError("unsupported or relocated configuration plan")
        plan = ConfigPlan(directory, root, payload["release_id"], payload["release_seal"],
                          tuple(payload["fleets"]), payload["inputs"],
                          tuple(ConfigChange(**change) for change in payload["changes"]),
                          payload["effects"])
        if plan.plan_id != plan_id or payload != plan.payload():
            raise PlanError("configuration plan manifest changed")
        for change in plan.changes:
            if change.after.get("kind") == "file":
                plan.content(change)
            elif change.after.get("kind") == "tree":
                for entry in change.after["files"].values():
                    plan.blob(entry["sha256"])
        if "fleet_sources" in plan.effects:
            sources = plan.effects["fleet_sources"]
            if not isinstance(sources, dict) or set(sources) != set(plan.fleets):
                raise PlanError("configuration sources do not cover the planned fleets")
            for item in sources.values():
                if not isinstance(item, dict) or set(item) != {"fleet", "projects"}:
                    raise PlanError("configuration source fields are incomplete")
                plan.frozen_input(item["fleet"], required=True)
                plan.frozen_input(item["projects"])
        return plan
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PlanError(f"cannot read configuration plan {plan_id}: {exc}") from exc


def read_rendered(data_root: Path, fingerprint: str) -> RenderedConfiguration:
    """Read the current operation's exact render; the operation owns its digest."""
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise PlanError("invalid rendered configuration fingerprint")
    root = _absolute(data_root)
    directory = root / "state/update-work/render"
    if directory.resolve() != directory or (directory / "render.json").is_symlink():
        raise PlanError("pending render is redirected")
    try:
        payload = json.loads((directory / "render.json").read_bytes())
        rendered = RenderedConfiguration(directory, root, payload["revision"], tuple(payload["fleets"]),
                                         payload["inputs"], tuple(ConfigChange(**c) for c in payload["changes"]),
                                         payload["effects"])
        if (payload != rendered.payload() or payload["data_root"] != str(root)
                or rendered.fingerprint != fingerprint
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rendered.revision)):
            raise PlanError("pending render changed or belongs to another root")
        for change in rendered.changes:
            if change.after.get("kind") == "file":
                rendered.content(change)
            elif change.after.get("kind") == "tree":
                for item in change.after["files"].values():
                    rendered.blob(item["sha256"])
        for item in rendered.effects.get("fleet_sources", {}).values():
            rendered.frozen_input(item["fleet"], required=True)
            rendered.frozen_input(item["projects"])
        return rendered
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PlanError(f"cannot read pending render: {exc}") from exc
