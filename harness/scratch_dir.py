"""Private throwaway directories for the A/B and Plane instruments.

A failed mktemp once produced an empty shell variable. In bash, cd "" kept
the starting directory, which the exit trap then deleted. Allocate here,
publish one receipt only after recording ownership, and never clean up from
the failure path. The shell keeps the receipt intact across a possible cd.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
MARKER = ".harness-scratch"


def refusal(raw: str, started_in: Path | None = None) -> str | None:
    """Return a reason without removing anything. Compare physical paths."""
    if not raw:
        return "the path is empty"
    path = Path(raw)
    if not path.is_absolute():
        return "the path is relative"
    physical = path.resolve(strict=True)
    if physical == Path("/"):
        return "it is the filesystem root"
    for kept, reason in (
        (Path.cwd(), "the current directory"),
        (started_in, "the directory this script was started in"),
        (CHECKOUT, "the checkout this helper is in"),
        (Path.home().resolve(), "the home directory"),
    ):
        if kept is not None and kept.is_relative_to(physical):
            return f"it is or holds {reason} ({kept})"
    if str(physical) != raw or not physical.is_dir():
        return "not a physical directory name"
    return None


def _identity(path: Path) -> list:
    info = path.lstat()
    return [str(path), info.st_dev, info.st_ino]


def make(template: str | None = None) -> str:
    """Return 'token physical-path'. The directory alone never licenses removal."""
    started_in = Path.cwd()
    if template is None:
        template = str(Path(os.environ.get("TMPDIR") or "/tmp") / "tmp.XXXXXX")
    spec = Path(template)
    if not spec.is_absolute() or not spec.name.endswith("XXXXXX"):
        raise ValueError("expected an absolute directory template ending in XXXXXX")
    parent = spec.parent.resolve(strict=True)
    prefix = spec.name[:-6] + secrets.token_hex(4)
    # Explicit dir prevents tempfile silently falling back on a full disk.
    raw = tempfile.mkdtemp(prefix=prefix, dir=parent)
    if why := refusal(raw, started_in):
        raise ValueError(why)
    path = Path(raw)
    if path.parent != parent or not path.name.startswith(prefix) or "\n" in raw:
        raise ValueError("unexpected temporary directory")
    data = json.dumps(
        {
            "start": str(started_in),
            "owner": _identity(path),
            "nonce": secrets.token_hex(16),
        }
    ).encode()
    with (path / MARKER).open("xb") as marker:
        marker.write(data)
    return f"{hashlib.sha256(data).hexdigest()} {raw}"


def remove(*receipts: str) -> int:
    """Fail closed per directory and still process the remaining receipts."""
    status = 0
    for receipt in receipts:
        token, _, raw = receipt.partition(" ")
        path = Path(raw)
        try:
            if raw and path.is_absolute():
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
            if why := refusal(raw):
                raise ValueError(why)
            marker = path / MARKER
            if not stat.S_ISREG(marker.lstat().st_mode):
                raise ValueError("invalid scratch marker")
            data = marker.read_bytes()
            if token != hashlib.sha256(data).hexdigest():
                raise ValueError("scratch marker changed")
            owner = json.loads(data)
            if owner["owner"] != _identity(path):
                raise ValueError("scratch ownership changed")
            if why := refusal(raw, Path(owner["start"]).resolve(strict=True)):
                raise ValueError(why)
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("safe directory removal unavailable")
            shutil.rmtree(path)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            print(f"scratch: refusing to remove {raw!r}: {exc}", file=sys.stderr)
            status = 1
    return status


def main(args: list[str]) -> int:
    if args[:1] == ["remove"] and len(args) > 1:
        return remove(*args[1:])
    if args[:1] != ["make"] or len(args) > 2:
        print(
            "usage: scratch_dir.py make [TEMPLATE] | remove RECEIPT...", file=sys.stderr
        )
        return 3
    try:
        print(make(*args[1:]), flush=True)
    except (OSError, ValueError, RuntimeError) as exc:
        print(
            f"FATAL: no temporary directory for this run: {exc}. Nothing was removed.",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
