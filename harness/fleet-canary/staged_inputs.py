"""Measure or compare a delivery owner's resolved, portable staging directory.

Use a private immutable stage containing only the resolved installable inputs
and their descriptors. Keep mutable native state and host-local substitutions
outside it. The delivery owner must publish the same stage after comparing it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


def resolve_staged_link(directory, link, active):
    """Resolve each component within the stage, including intermediate links."""
    if link in active:
        raise ValueError("cyclic link in staged inputs")
    target = Path(os.readlink(link))
    current = link.parent
    if target.is_absolute():
        raise ValueError("staged links must resolve inside the staged inputs")
    for part in target.parts:
        if part == "..":
            if current == directory:
                raise ValueError("staged links must resolve inside the staged inputs")
            current = current.parent
        else:
            current = current / part
            if stat.S_ISLNK(current.lstat().st_mode):
                current = resolve_staged_link(directory, current, active | {link})
    return current


def staged_identity(directory, *, profile_members=None):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("expected a staged directory")
    rows = []
    pending = list(directory.iterdir()) if profile_members is None else [directory / name for name in profile_members]
    while pending:
        path = pending.pop()
        relative = path.relative_to(directory).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            if profile_members is not None:
                raise ValueError("expected regular files and physical directories in the canary profile")
            resolve_staged_link(directory, path, set())
            path.stat()  # Native lookup must also succeed (e.g. a trailing slash on a file).
            rows.append([relative, "link", os.readlink(path)])
        elif stat.S_ISDIR(mode):
            rows.append([relative, "dir", stat.S_IMODE(mode)])
            pending.extend(path.iterdir())
        elif stat.S_ISREG(mode):
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(block)
            rows.append([relative, "file", stat.S_IMODE(mode), sha.hexdigest()])
        else:
            raise ValueError("special file in staged inputs")
    return identity_from_rows(rows)


def identity_from_rows(rows):
    """Hash the same relative descriptors for a staged tree or a retained render."""
    if not any(row[1] == "file" for row in rows):
        raise ValueError("empty staged inputs")
    # Match the original Path ordering (component by component).
    rows.sort(key=lambda row: Path(row[0]))
    packed = json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode()
    return {"scope": "staged-inputs", "schema": 1, "entries": len(rows),
            "sha256": hashlib.sha256(packed).hexdigest()}


def compare(directory, expected):
    if not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("expected the approved stage's full SHA-256")
    measured = staged_identity(directory)
    if measured["sha256"] != expected:
        raise ValueError("staged inputs differ from the approved digest")
    return measured


def authored_profile(directory, *, stage):
    """Measure the three authored inputs installed for this Claude control."""
    names = {"backend.py", "fleet.yaml", "library"}
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError("expected a physical canary profile directory")
    present = {path.name for path in directory.iterdir()}
    if not names <= present or (stage and present != names):
        raise ValueError("stage must contain exactly backend.py, fleet.yaml and library")
    if any(os.path.lexists(directory / name) for name in ("projects.yaml", "templates", "voices")):
        raise ValueError("unexpected authored input for the canary profile")
    if not stat.S_ISDIR((directory / "library").lstat().st_mode) or not all(
        stat.S_ISREG((directory / name).lstat().st_mode) for name in ("backend.py", "fleet.yaml")
    ):
        raise ValueError("expected regular manifest and backend files and a physical overlay library")
    return staged_identity(directory, profile_members=names) | {"scope": "authored-claude-control"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("measure").add_argument("directory", type=Path)
    sub.add_parser("profile").add_argument("directory", type=Path)
    check = sub.add_parser("compare")
    check.add_argument("directory", type=Path)
    check.add_argument("approved_sha256")
    args = parser.parse_args()
    try:
        if args.action == "profile":
            output = authored_profile(args.directory, stage=True)
        elif args.action == "compare":
            output = compare(args.directory, args.approved_sha256)
        else:
            output = staged_identity(args.directory)
        print(json.dumps(output, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Staged input measurement failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
