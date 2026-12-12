"""Measure the executable behind a canary provider PID observed by supervision."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat
import subprocess
import sys

from backend import stream_digest


def darwin_image(pid):
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    path = ctypes.create_string_buffer(4096)
    if libproc.proc_pidpath(pid, path, len(path)) <= 0:
        raise ValueError("cannot observe the provider executable path")
    return Path(os.fsdecode(path.value))


def mapped_on_darwin(pid, info):
    # The fields requested here contain only numeric IDs and the descriptor name.
    owner, *files = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "txt", "-FpfiD"],
        text=True, stderr=subprocess.DEVNULL, timeout=10,
    ).split("ftxt\n")
    expected = {f"D{info.st_dev:#x}", f"i{info.st_ino}"}
    return owner == f"p{pid}\n" and any(expected <= set(entry.splitlines()) for entry in files)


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
        digest = stream_digest(executable)
        after = os.fstat(executable.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("provider executable changed during measurement")
        # proc_pidpath identifies the main executable. Its pathname can have been
        # replaced since launch, so also require its device and inode in the
        # process's mapped text files before trusting bytes read through that name.
        if sys.platform == "darwin" and (darwin_image(pid) != image or not mapped_on_darwin(pid, after)):
            raise ValueError("provider executable differs from its mapped file")
        if not os.path.samestat(after, image.stat()):
            raise ValueError("provider executable changed during measurement")
    return digest
