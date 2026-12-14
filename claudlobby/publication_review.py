"""Shared enrollment for publication by the runtime and sibling host jobs."""

import os
from pathlib import Path
import stat

from .git_update import _write
from .supervision_inventory import InventoryError, read_bounded_regular

# Preserve the marker used by existing reviewed binary installations.
REVIEW_MARKER = "claude-review-required"


def review_required(root: Path) -> bool:
    """Retain the restriction even if the operator directory is lost."""
    for name in ("canary-promotion", REVIEW_MARKER):
        try:
            (root / "state" / name).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def record_enrollment(root: Path) -> bool:
    if not review_required(root):
        return False
    try:
        _write(root / "state" / REVIEW_MARKER, b"", replace=False)
    except FileExistsError:
        pass
    return True


def read_decision(root: Path, name: str, limit: int) -> bytes:
    directory = root / "state/canary-promotion"
    info = directory.lstat()
    if (directory.resolve(strict=True) != directory or not stat.S_ISDIR(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid()):
        raise InventoryError("private operator directory required")
    info, raw = read_bounded_regular(directory / name, limit)
    if info.st_uid != os.getuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
        raise InventoryError("private operator decision required")
    return raw
