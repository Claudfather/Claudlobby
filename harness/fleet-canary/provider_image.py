"""Measure the executable behind a canary provider PID observed by supervision."""

from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys


def darwin_image(pid):
    # proc_pidpath identifies the main executable. Its pathname can have been
    # replaced since launch, so also require its device and inode in the
    # process's mapped text files before trusting bytes read through that name.
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    path = ctypes.create_string_buffer(4096)
    if libproc.proc_pidpath(pid, path, len(path)) <= 0:
        raise ValueError("cannot observe the provider executable path")
    return Path(os.fsdecode(path.value))


def mapped_on_darwin(pid, info):
    fields = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "txt", "-FpfiD"],
        text=True, stderr=subprocess.DEVNULL, timeout=10,
    ).splitlines()
    if not fields or fields[0] != f"p{pid}":
        return False
    # These fields contain only numeric IDs and the descriptor name.
    entries = "\n".join(fields[1:]).split("ftxt\n")[1:]
    return any({f"D{info.st_dev:#x}", f"i{info.st_ino}"} <= set(entry.splitlines()) for entry in entries)


def provider_sha256(pid):
    if sys.platform == "linux":
        image = Path("/proc") / str(pid) / "exe"
    elif sys.platform == "darwin":
        image = darwin_image(pid)
    else:
        raise ValueError("unsupported native provider platform")
    with image.open("rb") as executable:
        before = os.fstat(executable.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("expected a regular provider executable")
        digest = hashlib.sha256()
        for block in iter(lambda: executable.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(executable.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("provider executable changed during measurement")
        if sys.platform == "darwin" and (darwin_image(pid) != image or not mapped_on_darwin(pid, after)):
            raise ValueError("provider executable differs from its mapped file")
        if not os.path.samestat(after, image.stat()):
            raise ValueError("provider executable changed during measurement")
    return digest.hexdigest()
