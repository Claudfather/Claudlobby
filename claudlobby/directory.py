"""Inventory of one published configuration generation."""

from dataclasses import dataclass, replace
from pathlib import Path

from .active_config import RuntimeReadStamp, read_current_snapshot, snapshot_context
from .command_result import CommandFailure
from .config_plan import PlanError
from .context import Context, resolve_paths
from .operation_context import directory_context, is_generated_caller
from .standalone.resources import PackageResources


# Frozen inputs for all fleets are held together in one JSON file.
MAX_DIRECTORY_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class PublishedDirectory:
    root: Path
    package: PackageResources
    snapshot: dict
    contexts: tuple[Context, ...]
    stamp: RuntimeReadStamp

    def check(self):
        self.stamp.check(self.root, package=self.package, max_bytes=MAX_DIRECTORY_BYTES)


def published_directory(root, fleet=None) -> PublishedDirectory:
    if fleet is not None and (not fleet.strip() or not fleet.isprintable()
                              or fleet in (".", "..") or Path(fleet).name != fleet):
        raise CommandFailure("invalid_argument", "--fleet must name one fleet")
    try:
        paths = resolve_paths(root=root)
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid host root") from exc
    package = paths.package
    if package.installation is None or not package.source_revision:
        raise CommandFailure("unavailable", "inventory requires a managed installation")
    try:
        snapshot, validated = read_current_snapshot(
            paths.root, installation=package.installation, revision=package.source_revision,
            max_bytes=MAX_DIRECTORY_BYTES)
        stamp = RuntimeReadStamp.from_snapshot(snapshot)
        entries = snapshot["fleets"]

        def frozen(*, root, fleet, package, bot=None):
            # Origin, destination and returned rows must belong to this same publication.
            if resolve_paths(root=root, package=package).root != paths.root or fleet not in entries:
                raise CommandFailure("conflict", "caller is outside this published inventory")
            return snapshot_context(paths.root, fleet, entries[fleet], bot=bot, package=package)

        if is_generated_caller():
            contexts = (directory_context(root=paths.root, fleet=fleet, package=package, resolver=frozen),)
        else:
            if fleet is not None and fleet not in entries:
                raise CommandFailure("not_found", "fleet is not published here")
            names = sorted(entries) if fleet is None else [fleet]
            contexts = tuple(replace(validated[name], paths=replace(validated[name].paths, package=package))
                             for name in names)
    except (PlanError, OSError) as exc:
        raise CommandFailure("unavailable", "published inventory unavailable") from exc
    except ValueError as exc:
        raise CommandFailure("conflict", "cannot verify the caller fleet") from exc
    return PublishedDirectory(paths.root, package, snapshot, contexts, stamp)
