"""Inventory of one published configuration generation."""

from dataclasses import dataclass
from pathlib import Path

from .active_config import RuntimeReadStamp, read_current_config, snapshot_context
from .command_result import CommandFailure
from .config_plan import PlanError
from .context import Context, resolve_paths
from .operation_context import directory_context, is_generated_caller
from .resources import PackageResources


@dataclass(frozen=True)
class PublishedDirectory:
    root: Path
    package: PackageResources
    snapshot: dict
    contexts: tuple[Context, ...]
    stamp: RuntimeReadStamp

    def check(self):
        self.stamp.check(self.root, package=self.package)


def published_directory(root, fleet=None) -> PublishedDirectory:
    try:
        paths = resolve_paths(root=root)
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid host root") from exc
    package = paths.package
    if package.installation is None or not package.source_revision:
        raise CommandFailure("unavailable", "inventory requires a managed installation")
    try:
        snapshot = read_current_config(paths.root, installation=package.installation,
                                       revision=package.source_revision)
        stamp = RuntimeReadStamp("git", source_revision=snapshot["revision"],
                                 config_fingerprint=snapshot["fingerprint"])
        selected = fleet
        if is_generated_caller():
            selected = directory_context(root=paths.root, fleet=fleet, package=package).fleet.name
        entries = snapshot["fleets"]
        if selected is not None and selected not in entries:
            raise CommandFailure("not_found", "fleet is not published here")
        names = sorted(entries) if selected is None else [selected]
        contexts = tuple(snapshot_context(paths.root, name, entries[name], bot=None, package=package)
                         for name in names)
    except (PlanError, OSError) as exc:
        raise CommandFailure("unavailable", "published inventory unavailable") from exc
    except ValueError as exc:
        raise CommandFailure("conflict", "cannot verify the caller fleet") from exc
    return PublishedDirectory(paths.root, package, snapshot, contexts, stamp)
