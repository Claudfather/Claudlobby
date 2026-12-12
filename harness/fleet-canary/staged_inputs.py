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


def staged_identity(directory):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("expected a staged directory")
    rows = []
    def fail(exc):
        raise exc

    paths = (Path(parent) / name for parent, dirs, files in os.walk(directory, onerror=fail)
             for name in [*dirs, *files])
    for path in sorted(paths):
        relative = path.relative_to(directory).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            if os.path.isabs(target) or not path.resolve(strict=True).is_relative_to(directory):
                raise ValueError("staged links must resolve inside the staged inputs")
            rows.append([relative, "link", target])
        elif stat.S_ISDIR(mode):
            rows.append([relative, "dir", stat.S_IMODE(mode)])
        elif stat.S_ISREG(mode):
            sha = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(block)
            rows.append([relative, "file", stat.S_IMODE(mode), sha.hexdigest()])
        else:
            raise ValueError("special file in staged inputs")
    if not any(row[1] == "file" for row in rows):
        raise ValueError("empty staged inputs")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("measure").add_argument("directory", type=Path)
    check = sub.add_parser("compare")
    check.add_argument("directory", type=Path)
    check.add_argument("approved_sha256")
    args = parser.parse_args()
    try:
        output = (compare(args.directory, args.approved_sha256) if args.action == "compare"
                  else staged_identity(args.directory))
        print(json.dumps(output, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Staged input measurement failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
