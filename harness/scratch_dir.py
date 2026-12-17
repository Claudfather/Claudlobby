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
import stat
import sys
import tempfile
from contextlib import contextmanager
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


def _identity(path: Path, info: os.stat_result) -> list:
    return [str(path), info.st_dev, info.st_ino]


def make(template: str | None = None) -> str:
    """Return 'token physical-path'. The directory alone never licenses removal."""
    started_in = Path.cwd()
    plane = template is None
    if template is None:
        template = str(started_in / (os.environ.get("TMPDIR") or "/tmp") / "tmp.XXXXXX")
    spec = Path(template)
    if not spec.is_absolute() or not spec.name.endswith("XXXXXX"):
        raise ValueError("expected an absolute directory template ending in XXXXXX")
    parent = spec.parent.resolve(strict=True)
    # Plane's socket must still fit wherever mktemp -d fit. Leave room
    # for tempfile's eight characters within the old ten-character suffix.
    prefix = spec.name[:-6] + secrets.token_hex(1 if plane else 4)
    # Explicit dir prevents tempfile silently falling back on a full disk.
    raw = tempfile.mkdtemp(prefix=prefix, dir=parent)
    if why := refusal(raw, started_in):
        raise ValueError(why)
    path = Path(raw)
    if path.parent != parent or not path.name.startswith(prefix) or "\n" in raw:
        raise ValueError("unexpected temporary directory")
    if plane and len(os.fsencode(path.name)) > len("tmp.XXXXXXXXXX"):
        raise ValueError("temporary directory name exceeds the Plane socket budget")
    data = json.dumps(
        {
            "start": str(started_in),
            "owner": _identity(path, path.lstat()),
            "nonce": secrets.token_hex(16),
        }
    ).encode()
    with (path / MARKER).open("xb") as marker:
        marker.write(data)
    return f"{hashlib.sha256(data).hexdigest()} {raw}"


@contextmanager
def _directory(name, *, dir_fd=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _empty(directory: int) -> None:
    """Walk only the verified descriptor. Keep its receipt until the end."""
    for root, dirs, files, fd in os.fwalk(topdown=False, dir_fd=directory):
        for name in files:
            if root != "." or name != MARKER:
                os.unlink(name, dir_fd=fd)
        for name in dirs:
            # fwalk lists links to directories here but does not follow them.
            if stat.S_ISLNK(os.lstat(name, dir_fd=fd).st_mode):
                os.unlink(name, dir_fd=fd)
            else:
                os.rmdir(name, dir_fd=fd)


def _remove_owned(path: Path, token: str) -> None:
    with _directory(path.parent) as parent, _directory(path.name, dir_fd=parent) as fd:
        info = os.fstat(fd)

        def open_marker(name, flags):
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)

        with open(MARKER, "rb", opener=open_marker) as marker:
            if not stat.S_ISREG(os.fstat(marker.fileno()).st_mode):
                raise ValueError("invalid scratch marker")
            data = marker.read()
        if token != hashlib.sha256(data).hexdigest():
            raise ValueError("scratch marker changed")
        owner = json.loads(data)
        if owner["owner"] != _identity(path, info):
            raise ValueError("scratch ownership changed")
        if why := refusal(str(path), Path(owner["start"]).resolve(strict=True)):
            raise ValueError(why)

        def check_name():
            if not os.path.samestat(info, os.lstat(path.name, dir_fd=parent)):
                raise ValueError("scratch directory replaced")

        check_name()
        _empty(fd)
        check_name()
        # Never rmdir the published name. Move it under a private parent
        # and check the inode again in case a replacement won the rename.
        stage = ".scratch-" + secrets.token_hex(16)
        os.mkdir(stage, 0o700, dir_fd=parent)
        with _directory(stage, dir_fd=parent) as private:
            os.rename(path.name, "owned", src_dir_fd=parent, dst_dir_fd=private)
            if not os.path.samestat(info, os.lstat("owned", dir_fd=private)):
                raise ValueError(f"replacement preserved at {path.parent / stage / 'owned'}")
            os.unlink(MARKER, dir_fd=fd)
            os.rmdir("owned", dir_fd=private)
        os.rmdir(stage, dir_fd=parent)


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
            _remove_owned(path, token)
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
