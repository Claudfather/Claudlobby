"""Git publication through the single current update record.

The caller holds the update lock and maintenance fence. Desired bytes remain
in the frozen render; only before bytes and progress belong to publication.
Historical activation journals are strictly read-only evidence. Replacement
workspaces stay beside targets so recovery never crosses filesystems.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from .config_plan import RenderedConfiguration, PlanError, _digest, _json, _sync, path_state, read_plan, read_rendered
from .git_update import left_running


class ConfigInstallError(PlanError):
    """Unproven or changed configuration state; stop without overwriting it."""


class PublicationConflict(ConfigInstallError):
    """An observed destination differs from the approved journal."""


@dataclass(frozen=True)
class ConfigInstall:
    directory: Path
    plan_id: str
    status: str
    progress: tuple[str, ...]


def _location(root: Path, activation_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", activation_id):
        raise ConfigInstallError("supply an explicit simple activation id")
    root = Path(root).absolute().resolve()
    directory = root / "state/activations" / activation_id / "config"
    if directory.resolve() != directory:
        raise ConfigInstallError("configuration activation store is redirected")
    return directory


def _write_new(path: Path, content: bytes, mode: int = 0o600) -> None:
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _save(directory: Path, journal: dict) -> None:
    """Persist only through the held current-update record, never an old journal."""
    if journal["schema"] != 2 or "_persist" not in journal:
        raise ConfigInstallError("historical configuration journals are read-only")
    journal["_persist"]({key: value for key, value in journal.items() if not key.startswith("_")})


def _blob(directory: Path, digest: str, plan: RenderedConfiguration | None = None) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ConfigInstallError("invalid configuration backup digest")
    path = directory / "blobs" / digest
    if plan is not None and not path.exists() and not path.is_symlink():
        return plan.blob(digest)
    if (path.parent.is_symlink() or path.is_symlink() or not path.is_file()
            or path.resolve() != path):
        raise ConfigInstallError(f"missing configuration backup: {digest}")
    content = path.read_bytes()
    if _digest(content) != digest:
        raise ConfigInstallError(f"changed configuration backup: {digest}")
    return content


def _load(directory: Path) -> dict:
    path = directory / "journal.json"
    try:
        if directory.resolve() != directory or path.is_symlink():
            raise ConfigInstallError("configuration journal is redirected")
        envelope = json.loads(path.read_bytes())
        journal = envelope["journal"]
        if (_digest(_json(journal)) != envelope["sha256"]
                or journal["schema"] not in (1, 2)
                or journal["directory"] != str(directory)):
            raise ConfigInstallError("configuration journal identity changed")
        if journal["schema"] == 1:
            if "p-" + _digest(_json(journal["plan"])) != journal["plan_id"]:
                raise ConfigInstallError("configuration journal identity changed")
        else:
            # _location fixes this path at ROOT/state/activations/ID/config.
            # Retain one verified plan in memory, not in the progress record.
            journal["_plan"] = read_plan(directory.parents[3], journal["plan_id"])
        for digest in journal["blobs"]:
            _blob(directory, digest)
        return journal
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, ConfigInstallError):
            raise
        raise ConfigInstallError(f"cannot read configuration journal: {exc}") from exc


def _result(directory: Path, journal: dict) -> ConfigInstall:
    return ConfigInstall(directory, journal["plan_id"], journal["status"],
                         tuple(row["status"] for row in journal["rows"]))


def read_config_install(data_root: Path, activation_id: str) -> ConfigInstall:
    """Read recovery metadata without importing the selected application release."""
    directory = _location(data_root, activation_id)
    return _result(directory, _load(directory))


def _desired(after: dict) -> dict:
    if after["kind"] != "tree":
        return {**after, **({"entries": {}} if after["kind"] == "directory" else {})}
    node = {"kind": "directory", "mode": after["mode"], "entries": {}}
    for relative, entry in after["files"].items():
        parts = Path(relative).parts
        if not parts or Path(relative).is_absolute() or any(p in (".", "..") for p in parts):
            raise ConfigInstallError("invalid frozen tree path")
        parent = node
        for part in parts[:-1]:
            parent = parent["entries"].setdefault(
                part, {"kind": "directory", "mode": 0o755, "entries": {}})
        parent["entries"][parts[-1]] = {"kind": "file", **entry}
    return node


def review_nodes(change) -> tuple[dict, dict]:
    """The node a plan froze at its target, and the node applying it produces.

    Both are path_state's node shape, and an applied row is held to the second
    (_check_rows), so equal nodes mean apply would rewrite what is already
    there. Reads the plan's record only, never the live target: review
    surfaces call this, no write path does (#2449).
    """
    return change.before["node"], _desired(change.after)


def _modeless(node: dict) -> dict:
    return {key: {name: _modeless(child) for name, child in value.items()} if key == "entries" else value
            for key, value in node.items() if key != "mode"}


def change_effect(change) -> str:
    """What applying one planned change does to its target as the plan froze it.

    "unchanged": apply would rewrite the same bytes, modes and link targets.
    "mode": only permission bits differ. "content": anything else, such as
    bytes, a kind, a link target, or a tree entry added or removed.
    """
    before, after = review_nodes(change)
    if before == after:
        return "unchanged"
    return "mode" if _modeless(before) == _modeless(after) else "content"


def _is_of(target: str, homes) -> bool:
    return any(Path(target).is_relative_to(home) for home in homes)


def bots_reached(render) -> set[str]:
    """The bots ("team/bot") for which a render writes something anew: in their folder, their service among it, or their
    Telegram list. ``render`` may still be in memory (``config_plan.ConfigPlanBuilder``)."""
    changes = render.changes.values() if isinstance(render.changes, dict) else render.changes
    anew = [change.target for change in changes if change_effect(change) != "unchanged"]
    return {bot for bot, homes in render.effects["bot_paths"].items() if any(_is_of(target, homes) for target in anew)}


def _published_here(plan: RenderedConfiguration, operation: dict) -> list:
    """The changes that this update writes or proves: all of the plan but those of the bots that it leaves running
    (``stays_up``). Nothing changes in their files, and such a bot may write some of them itself meanwhile, like the
    answers to its own questions about Telegram."""
    running = left_running(operation)
    if not running:
        return list(plan.changes)
    if reached := bots_reached(plan).intersection(running):
        raise ConfigInstallError(f"publication would change a bot that keeps running: {', '.join(sorted(reached))}")
    homes = [home for bot in running for home in plan.effects["bot_paths"][bot]]
    return [change for change in plan.changes if not _is_of(change.target, homes)]


def _backup(path: Path, node: dict, contents: dict, staged: set[str], plan: RenderedConfiguration) -> None:
    if node["kind"] == "file":
        if node["sha256"] in staged:
            plan.blob(node["sha256"])  # A filename alone is not verified recovery content.
            return  # The reviewed desired set already retains these exact bytes.
        data = path.read_bytes()
        if _digest(data) != node["sha256"]:
            raise ConfigInstallError("configuration changed while backing up")
        contents[node["sha256"]] = data
    elif node["kind"] == "directory":
        for name, child in node["entries"].items():
            _backup(path / name, child, contents, staged, plan)


def _shared_outputs(plan):
    """A typed update never writes a declaration. Only channel access is both input and output."""
    if "update_intent" not in plan.effects:
        return set()
    declarations = {item["path"] for pair in plan.effects["fleet_sources"].values() for item in pair.values()}
    from .config_plan import channel_access_paths
    shared = channel_access_paths(plan.effects)
    targets = {change.target for change in plan.changes}
    if "authored_edit" in plan.effects or declarations & targets:
        raise ConfigInstallError("an update cannot write a fleet or project declaration")
    if targets.intersection(plan.inputs) != shared:
        raise ConfigInstallError("the update has an unrecognized shared output")
    for change in plan.changes:
        if change.target in shared and (
                change.before["node"]["kind"] not in ("file", "absent")
                or change.after["kind"] != "file" or change.before != plan.inputs[change.target]["state"]
                or change.before["resolved"] != change.target
                or plan.effects["update_intent"] == "software" and change.before["node"] != change.after):
            raise ConfigInstallError("channel access changed or cannot be published safely")
    return shared


def outputs_put_right(plan, current) -> list[dict]:
    """Every generated file that is not as it was published, and what a yes to this plan does to it. Nobody may lose
    a change of theirs without having read its name first. A missing folder is named once, for all that was in it."""
    from .published_state import _ALWAYS_DIFFER

    found = {}

    def look(path, was, now, then):
        if now in (was, then):
            return
        if was["kind"] == now["kind"] == "directory":
            for name in was["entries"] | now["entries"]:
                look(path / name, *(node.get("entries", {}).get(name, {"kind": "absent"}) for node in (was, now, then)))
            return
        if now["kind"] != "absent":
            state = "removed" if then["kind"] == "absent" else "replaced"
        else:
            state = "missing" if then == was else "missing_changed"
            while not os.path.lexists(path.parent):
                path = path.parent
        found[str(path)] = state if found.get(str(path), state) == state else "missing_changed"

    published = {row["target"]: _desired(row["state"]) for row in current["owned_outputs"]}
    for change in plan.changes:
        now, then = review_nodes(change)
        was = published.get(change.target, {"kind": "absent"})
        # A plain folder holds what is a bot's own, and names no file here.
        if change.after["kind"] != "directory" and Path(change.target).name not in _ALWAYS_DIFFER:
            look(Path(change.target), was, now, then)
    return [{"path": path, "state": found[path]} for path in sorted(found)]


def check_publication_targets(plan, current):
    """A software update cannot repair drift by overwriting someone's changed settings."""
    _shared_outputs(plan)
    if plan.effects["update_intent"] == "software":
        published = {row["target"]: _desired(row["state"]) for row in current["owned_outputs"]
                     if row["state"]["kind"] != "directory"}
        for change in plan.changes:
            if change.before["node"] != published.get(change.target):
                raise ConfigInstallError(f"published output changed at {change.target}")
            published.pop(change.target)
        # A previous cleanup of an obsolete link is not a permanent output.
        if any(node["kind"] != "absent" for node in published.values()):
            raise ConfigInstallError("an update would omit a published output")


def _prepare_rows(plan, changes):
    rows, contents = {}, {}
    shared = _shared_outputs(plan)
    staged = {path.name for path in (plan.directory / "files").iterdir()}
    reserved = [plan.data_root / "state" / name
                for name in ("activations", "config-plans", "releases", "plane", "owner", "update-work", "left")
                ] + [plan.data_root / "state/update.json", plan.data_root / "state/config.json"]
    for change in changes:
        target = Path(change.target)
        # The leaf itself may be an owned symlink into the old selected
        # release. Replacement renames that leaf; it does not write through
        # it. Resolve only its parent so redirected ancestry stays protected.
        leaf = target.parent.resolve() / target.name
        if any(leaf.is_relative_to(p) or p.is_relative_to(leaf) for p in reserved):
            raise ConfigInstallError(f"configuration output overlaps protected state: {target}")
        after = _desired(change.after)
        unchanged = change.before["node"] == after
        # Access.json and other file outputs may need parents not explicitly
        # emitted by the compositor. Record each ensure without owning its future mutable children.
        parent = target.parent
        while not unchanged and not parent.exists():
            rows.setdefault(str(parent), {
                "target": str(parent), "before": path_state(parent),
                "after": {"kind": "directory", "mode": 0o755, "entries": {}},
                "ensure": True, "parent": str(parent.parent.resolve()), "status": "pending"})
            parent = parent.parent
        if not unchanged and not parent.is_dir():
            raise ConfigInstallError(f"configuration parent is not a directory: {parent}")
        rows[str(target)] = {
            "target": str(target), "before": change.before,
            "after": after, "ensure": change.after["kind"] == "directory",
            "parent": str(target.parent.resolve()), "status": "pending"}
        if str(target) == plan.effects.get("authored_edit"):
            if change.before["node"]["kind"] != "file" or after["kind"] != "file":
                raise ConfigInstallError("a reviewed declaration must replace an ordinary file")
            rows[str(target)]["authored"] = True
        if str(target) in plan.effects.get("rewritten", ()):
            rows[str(target)]["rewritten"] = True
        if str(target) in shared:
            rows[str(target)]["shared"] = True
        if rows[str(target)]["ensure"] and change.before["node"]["kind"] != "absent":
            raise ConfigInstallError("an ensured directory must have been absent in the plan")
        if not unchanged:
            _backup(target, change.before["node"], contents, staged, plan)
    return rows, contents


def _identity(path: Path) -> list[int]:
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _is_still(path: Path, saved: list[int] | None) -> bool:
    """Whether this is still the folder of the saved identity. Its device number does not count: macOS
    gives a volume that number when it mounts it, so a restart of the computer can change it."""
    return saved is not None and _identity(path)[1] == saved[1]


def _matches(row: dict, node: dict) -> bool:
    target = Path(row["target"])
    return str(target.parent.resolve()) == row["parent"] and path_state(target)["node"] == node


def _ensured(row: dict) -> bool:
    target = Path(row["target"])
    return (str(target.parent.resolve()) == row["parent"] and target.is_dir()
            and not target.is_symlink() and _is_still(target, row.get("identity"))
            and target.stat().st_mode & 0o777 == row["after"]["mode"])


#: What a settings file that an update rewrites is called from then on. A taken name gets a number.
_BESIDE = ".before-connectors"


def _is_one(beside: Path, target: Path) -> bool:
    try:
        return os.path.samestat(beside.lstat(), target.lstat())
    except FileNotFoundError:
        return False


def _publish_rewritten(directory: Path, journal: dict, row: dict, workspace: Path, at_desired: bool) -> bool:
    """Put the new settings file in, with the one from before beside it. False when that one stays (``_leave``).

    The file from before gets its second name before it loses its first, so it is that file itself, with its permissions,
    and one of the two is there whenever a run is cut off. No name that is taken is touched."""
    target, original, number = Path(row["target"]), row["work"]["original"], 1
    if not at_desired and not os.path.lexists(row.get("kept") or ""):
        row.pop("kept", None)  # A run was cut off in ``_leave``: the second name is gone, and nothing says so yet.
    try:
        while row.get("kept") is None and not at_desired:
            beside = target.with_name(target.name + _BESIDE + (f"-{number}" if number > 1 else ""))
            try:
                os.link(target, beside, follow_symlinks=False)
            except FileExistsError:
                if not _is_one(beside, target):  # else a run was cut off right after it
                    number += 1
                    continue
            row["kept"] = str(beside)
            _save(directory, journal)
        if not at_desired:
            if not _matches(row, original):
                return _leave(directory, journal, row)
            _replace(workspace / "next", target)
    except OSError as exc:
        if not _matches(row, row["work"]["desired"]):
            return _leave(directory, journal, row, exc.strerror)
    if row.get("kept") and path_state(Path(row["kept"]))["node"] not in (original, {"kind": "absent"}):
        # Saved in the last instant, into the file that has only its second name by now.
        _replace(Path(row["kept"]), target)
        return _leave(directory, journal, row)
    return True


def _leave(directory: Path, journal: dict, row: dict, why: str | None = None) -> bool:
    """The settings file stays: a person saved it since the update compared it, or it can't be replaced, and ``why``. No bot
    waits for that. They get what was compared, and what was saved goes in with ``claudlobby config apply``."""
    if (kept := row.pop("kept", None)) is not None and _is_one(Path(kept), Path(row["target"])):
        Path(kept).unlink()
    row.update(status="left", left=why)
    _save(directory, journal)
    _cleanup(directory, journal, row)
    return False


def _remaining(actual: dict, expected: dict) -> bool:
    """A cleanup may have removed entries, but may never change or add them."""
    if actual.get("kind") == expected.get("kind") == "directory":
        return (actual["mode"] in (expected["mode"], expected["mode"] | 0o700)
                and all(name in expected["entries"] and _remaining(child, expected["entries"][name])
                        for name, child in actual["entries"].items()))
    return actual == expected


def _workspace(row: dict) -> Path | None:
    work = row["work"]
    path = Path(work["path"])
    if (work.get("cleaning") and row["status"] in ("applied", "left")
            and path_state(path)["node"]["kind"] == "absent"):
        return None  # deletion completed before its final journal update
    if (path.parent != Path(row["target"]).parent or path.is_symlink()
            or not path.is_dir() or not _is_still(path, work["identity"])):
        raise ConfigInstallError(f"replacement workspace changed: {path}")
    allowed = {"next": work["desired"], "previous": work["original"]}
    for child in path.iterdir():
        actual = path_state(child)["node"]
        if (row.get("authored") or row.get("shared")) and row["status"] == "installing" and child.name == "previous":
            continue  # A concurrent save may have reached the private before-image.
        if (child.name not in allowed
                or not (_remaining(actual, allowed[child.name]) if work.get("cleaning")
                        else actual == allowed[child.name])):
            raise ConfigInstallError(f"replacement workspace content changed: {child}")
    return path


def _check_rows(journal: dict) -> None:
    for row in journal["rows"]:
        status = row["status"]
        if row.get("rewritten") and status in ("pending", "installing", "applied", "left"):
            valid = True  # A person may save it at any moment, and what they save stays (_leave).
        elif status == "pending":
            valid = path_state(Path(row["target"])) == row["before"]
        elif status == "applied":
            valid = _ensured(row) if row["ensure"] else _matches(row, row["after"])
        elif status == "installing":
            workspace = _workspace(row)
            work = row["work"]
            valid = (_matches(row, work["original"]) or _matches(row, work["desired"])
                     or (_matches(row, {"kind": "absent"})
                         and (row.get("authored") or row.get("shared")
                              or path_state(workspace / "previous")["node"] == work["original"])))
        else:
            raise ConfigInstallError("unsupported publication progress")
        if not valid:
            raise PublicationConflict(f"foreign configuration change at {row['target']}")
        if "work" in row:
            _workspace(row)


def _materialize(path: Path, node: dict, read) -> None:
    kind = node["kind"]
    if kind == "file":
        _write_new(path, read(node["sha256"]), node["mode"])
    elif kind == "symlink":
        path.symlink_to(node["target"])
    elif kind == "directory":
        path.mkdir(mode=0o700)
        for name, child in node["entries"].items():
            if Path(name).name != name or name in (".", ".."):
                raise ConfigInstallError("invalid backup child name")
            _materialize(path / name, child, read)
        path.chmod(node["mode"])
        _sync(path)
    elif kind != "absent":
        raise ConfigInstallError(f"unsupported configuration kind: {kind}")


def _replace(source: Path, target: Path) -> None:
    os.replace(source, target)
    _sync(source.parent)
    if target.parent != source.parent:
        _sync(target.parent)


def _begin(directory: Path, journal: dict, row: dict) -> None:
    target = Path(row["target"])
    original = row["before"]["node"]
    desired = row["after"]
    if not _matches(row, original):
        raise ConfigInstallError(f"foreign configuration change at {target}")
    workspace = Path(tempfile.mkdtemp(prefix=f".claudlobby-config-{directory.parent.name}-",
                                     dir=target.parent))
    try:
        _materialize(workspace / "next", desired,
                     lambda digest: _blob(directory, digest, journal["_plan"]))
        _sync(workspace)
        _sync(workspace.parent)
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)  # Nothing on record names it yet.
        raise
    row["work"] = {"path": str(workspace), "identity": _identity(workspace),
                   "original": original, "desired": desired}
    if row["ensure"]:
        row["identity"] = _identity(workspace / "next")
    row["status"] = "installing"
    _save(directory, journal)  # intent durable BEFORE any live rename


def _publish_exclusive(row, workspace):
    """Move the actual before-image aside, then publish without replacing a local save."""
    target = Path(row["target"])
    original, desired = row["work"]["original"], row["work"]["desired"]
    previous, replacement = workspace / "previous", workspace / "next"
    found = path_state(previous)["node"]
    label = "channel access" if row.get("shared") else "reviewed declaration"
    if original["kind"] != "absent" and (
            found["kind"] == "absent" or (found == original and _matches(row, original))):
        if not _matches(row, original):
            raise ConfigInstallError(f"{label} changed at {target}")
        previous.unlink(missing_ok=True)
        _replace(target, previous)
        found = path_state(previous)["node"]
    if found != original:
        # The reviewed path changed before the move. Restore only if it is still
        # empty, and keep the displaced bytes if a further save already won.
        try:
            os.link(previous, target, follow_symlinks=False)
        except FileExistsError as exc:
            raise ConfigInstallError(
                f"{label} changed at {target}; retained at {previous}") from exc
        _sync(target.parent)
        previous.unlink()
        _sync(workspace)
        raise ConfigInstallError(f"{label} changed at {target}; local edit restored")
    if _matches(row, desired):
        if row.get("shared") and not target.samefile(replacement):
            raise ConfigInstallError(f"{label} replaced at {target}")
        return  # The same no-clobber publication survived an interruption.
    try:
        os.link(replacement, target)
    except FileExistsError as exc:
        raise ConfigInstallError(f"{label} changed at {target}") from exc
    if not _matches(row, desired):
        raise ConfigInstallError(f"{label} changed during publication at {target}")


def _finish(directory: Path, journal: dict, row: dict) -> None:
    workspace = _workspace(row)
    target = Path(row["target"])
    work = row["work"]
    desired, original = work["desired"], work["original"]
    at_desired = _matches(row, desired)
    if row["ensure"] and row["status"] == "installing":
        at_desired = at_desired and _ensured(row)
    if row.get("authored") or row.get("shared"):
        _publish_exclusive(row, workspace)
    elif row.get("rewritten"):
        if not _publish_rewritten(directory, journal, row, workspace, at_desired):
            return
    elif not at_desired:
        if _matches(row, original):
            if original["kind"] == "directory" or desired["kind"] in ("directory", "absent"):
                if original["kind"] != "absent":
                    _replace(target, workspace / "previous")
            # Files and symlinks replace atomically, keeping the exact before
            # bytes in the durable store. Nonempty trees need two renames.
        elif not (_matches(row, {"kind": "absent"})
                  and path_state(workspace / "previous")["node"] == original):
            raise ConfigInstallError(f"foreign configuration change at {target}")
        if desired["kind"] != "absent":
            if path_state(workspace / "next")["node"] != desired:
                raise ConfigInstallError(f"replacement content is missing: {target}")
            _replace(workspace / "next", target)
    # Recovery may observe a rename that reached the filesystem just before
    # the interrupted process could fsync its directory entries.
    _sync(target.parent)
    _sync(workspace)
    row["status"] = "applied"
    if row["ensure"] or row.get("authored") or row.get("shared") or row.get("rewritten"):
        # Keep the existing checkpoint for concurrent edits, and for a folder: once it is in place, something may
        # write into it, and only a folder on record as applied is taken with what is in it.
        _save(directory, journal)
    # For generated files, "installing" already covers an interrupted rename.
    # _cleanup verifies the workspace and saves both the result and the cleanup
    # intent before removing anything.
    _cleanup(directory, journal, row)


def _cleanup(directory: Path, journal: dict, row: dict) -> None:
    if "work" not in row:
        return
    workspace = _workspace(row)
    # Each remaining entry is verified against the recorded before/after, not
    # merely trusted because a directory happens to have our naming prefix.
    row["work"]["cleaning"] = True
    _save(directory, journal)
    if workspace is not None:
        # Read-only authored subdirectories are valid before snapshots. Make
        # only the verified private trash traversable/removable, after recording
        # cleanup intent. The backup still retains its exact original modes.
        for parent, _, _ in os.walk(workspace, followlinks=False):
            path = Path(parent)
            path.chmod(path.stat().st_mode & 0o7777 | 0o700)
        shutil.rmtree(workspace)
    _sync(Path(row["work"]["path"]).parent)
    del row["work"]
    _save(directory, journal)


def _apply(directory, journal):
    _check_rows(journal)
    journal["status"] = "applying"
    _save(directory, journal)
    for row in journal["rows"]:
        if row["status"] == "pending":
            if row["before"]["node"] == row["after"]:
                row["status"] = "applied"
                _save(directory, journal)
            elif not row.get("rewritten"):
                _begin(directory, journal, row)
            else:
                try:
                    _begin(directory, journal, row)
                except (ConfigInstallError, OSError) as exc:
                    _leave(directory, journal, row, (getattr(exc, "strerror", None) or str(exc))
                           if _matches(row, row["before"]["node"]) else None)
        if row["status"] == "installing":
            _finish(directory, journal, row)
        else:
            _cleanup(directory, journal, row)
    _check_rows(journal)
    journal["status"] = "applied"
    _save(directory, journal)


def _publication(plan: RenderedConfiguration, store, *, required: bool):
    """Bind recovery to the locked current update, never a nested journal."""
    operation = store.load()
    if (operation is None or store.root != plan.data_root
            or operation.get("config_fingerprint") != plan.fingerprint
            or operation.get("update_intent") != plan.effects.get("update_intent")
            or operation.get("target") != plan.revision):
        raise ConfigInstallError("publication differs from the current update")
    if read_rendered(plan.data_root, plan.fingerprint) != plan:
        raise ConfigInstallError("pending configuration render changed")
    directory = store.work / "publication"
    if directory.resolve() != directory:
        raise ConfigInstallError("publication backup store is redirected")

    def persist(payload):
        operation["publication"] = payload
        store.save(operation)

    journal = operation.get("publication")
    if journal is None:
        if required:
            raise ConfigInstallError("configuration publication is not prepared")
        return directory, None, persist
    if (not isinstance(journal, dict) or journal.get("schema") != 2
            or journal.get("directory") != str(directory)
            or journal.get("fingerprint") != plan.fingerprint):
        raise ConfigInstallError("configuration publication identity changed")
    expected = {change.target: change for change in _published_here(plan, operation)}
    actual = {row["target"]: row for row in journal["rows"]}
    if len(actual) != len(journal["rows"]) or not set(expected).issubset(actual):
        raise ConfigInstallError("configuration publication coverage changed")
    authored = plan.effects.get("authored_edit")
    shared = _shared_outputs(plan)
    if authored is not None and (authored not in expected or journal["rows"][0]["target"] != authored):
        raise ConfigInstallError("configuration publication must check the authored declaration first")
    for target, row in actual.items():
        if bool(row.get("shared")) != (target in shared):
            raise ConfigInstallError("configuration publication changed which paths are shared")
        if bool(row.get("authored")) != (target == authored):
            raise ConfigInstallError("configuration publication changed which path is authored")
        if bool(row.get("rewritten")) != (target in plan.effects.get("rewritten", ())):
            raise ConfigInstallError("configuration publication changed which paths are rewritten")
        if target in expected:
            change = expected[target]
            if (row["before"] != change.before or row["after"] != _desired(change.after)
                    or row["ensure"] is not (change.after["kind"] == "directory")):
                raise ConfigInstallError("configuration publication bytes changed")
        elif (not row["ensure"] or row["before"]["node"] != {"kind": "absent"}
                or row["after"] != {"kind": "directory", "mode": 0o755, "entries": {}}
                or not any(Path(item).is_relative_to(target) and item != target for item in expected)):
            raise ConfigInstallError("configuration publication includes an unowned parent")
        if "work" in row and (row["work"]["original"] != row["before"]["node"]
                              or row["work"]["desired"] != row["after"]):
            raise ConfigInstallError("configuration replacement differs from its reviewed bytes")
    for digest in journal["blobs"]:
        _blob(directory, digest)
    journal = {**journal, "_plan": plan, "_persist": persist}
    _check_rows(journal)
    if "update_intent" in plan.effects and operation["phase"] != "prepare":
        # The journal checks shared destinations. The last full pre-stop check in
        # _verify_prepared_update binds the declarations. Later edits stay pending.
        omit = set(shared)
        omit.update(item["path"] for pair in plan.effects["fleet_sources"].values() for item in pair.values())
        # Host jobs (including restart notice) were rendered from the same snapshot.
        if plan.effects["update_intent"] == "settings":
            omit.update(plan.effects.get("settings_sources", ()))
            omit.add(plan.effects.get("host_policy_path"))
        # Live inputs take precedence even when the same file also supplies copied settings.
        for role in ("restore_accounts", "restore_charters"):
            omit.difference_update(map(os.path.abspath, plan.effects.get(role, {}).values()))
        replace(plan, inputs={key: row for key, row in plan.inputs.items() if key not in omit},
                changes=()).check_inputs()
    return directory, journal, persist


def prepare_publication(plan: RenderedConfiguration, store) -> str:
    """Retain changed before bytes; progress lives in the single update record.

    The update owner holds the lock and rechecks input freshness before effects.
    This step changes no generated destination and calls no native service.
    """
    directory, existing, persist = _publication(plan, store, required=False)
    if existing is not None:
        return existing["status"]
    plan.check_inputs()
    rows, contents = _prepare_rows(plan, _published_here(plan, store.load()))
    authored = plan.effects.get("authored_edit")
    ordered = sorted(rows, key=lambda path: (path != authored, path))
    journal = {"schema": 2, "directory": str(directory), "fingerprint": plan.fingerprint,
               "status": "prepared", "blobs": sorted(contents),
               "rows": [rows[path] for path in ordered], "_plan": plan, "_persist": persist}
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    blobs = directory / "blobs"
    if blobs.resolve() != blobs:
        raise ConfigInstallError("publication backup store is redirected")
    blobs.mkdir(mode=0o700, exist_ok=True)
    for digest, content in contents.items():
        path = blobs / digest
        if path.exists() or path.is_symlink():
            if _blob(directory, digest) != content:
                raise ConfigInstallError("publication backup changed")
        else:
            _write_new(path, content)
    _sync(blobs)
    _sync(directory)
    _sync(directory.parent)
    plan.check_inputs()
    _check_rows(journal)
    _save(directory, journal)
    return journal["status"]


def _inputs_stand(plan, operation, journal):
    """Local edits after quiescence must also refuse before publication. Beside bots that run on it's the team's file and
    everything that is written anew (`_check_rows`): such a bot may write what a render reads of it."""
    if journal["status"] == "prepared" and plan.effects.get("authored_edit") and not left_running(operation):
        plan.check_inputs()


def look_before_publication(plan: RenderedConfiguration, store) -> None:
    """The looks with which ``apply_publication`` begins, for a change that does something right before it. Writes nothing."""
    _, journal, _ = _publication(plan, store, required=True)
    _inputs_stand(plan, store.load(), journal)
    _check_rows(journal)


def apply_publication(plan: RenderedConfiguration, store) -> str:
    """Publish/resume after quiet/code/dependency steps under the current fence."""
    operation = store.load()
    if operation is None or operation.get("phase") != "publish" or operation.get("maintenance") is not True:
        raise ConfigInstallError("configuration publication requires the current update maintenance phase")
    directory, journal, _ = _publication(plan, store, required=True)
    if journal["status"] not in {"prepared", "applying", "applied"}:
        raise ConfigInstallError("configuration publication cannot resume from this state")
    _inputs_stand(plan, operation, journal)
    _apply(directory, journal)
    return journal["status"]


def verify_publication(plan: RenderedConfiguration, store, *, applied: bool) -> None:
    """The frozen render, journal and live outputs must agree on both sides of the commit."""
    _, journal, _ = _publication(plan, store, required=True)
    expected = "applied" if applied else "prepared"
    if journal["status"] != expected or any(row["status"] != ("applied" if applied else "pending")
                                            or "work" in row for row in journal["rows"]):
        raise ConfigInstallError("the configuration publication is incomplete")


def verify_authored_publication(plan: RenderedConfiguration, store) -> None:
    """Re-observe the claimed declaration before committing effective configuration."""
    try:
        if not plan.effects.get("authored_edit"):
            raise ConfigInstallError("reviewed declaration is missing from the render")
        _, journal, _ = _publication(plan, store, required=True)
        row = journal["rows"][0]  # _publication binds the authored row to the first position.
        if journal["status"] != "applied" or row["status"] != "applied":
            raise ConfigInstallError("reviewed declaration has not been published")
        if not _matches(row, row["after"]):
            raise ConfigInstallError(f"reviewed declaration changed at {row['target']}")
    except (PlanError, OSError) as exc:
        raise ConfigInstallError(
            f"{exc}. Preserve any local edits, restore the reviewed publication, "
            "then continue the original update.") from exc
