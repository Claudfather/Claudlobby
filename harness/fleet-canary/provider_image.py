"""Measure the executable behind a canary provider PID observed by supervision."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import re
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


def mapped_on_darwin(pid, image, info):
    # proc_pidpath names the main image. Only accept a single text record for
    # that name, with the same device and inode as the file we actually read.
    records = subprocess.check_output(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "txt", "-F0pfiDn"],
        stderr=subprocess.DEVNULL, timeout=10,
    ).split(b"\0\n")
    if records[0] != f"p{pid}".encode() or records[-1]:
        return False
    name = b"n" + os.fsencode(image)
    files = (set(record.split(b"\0")) for record in records[1:-1])
    matches = [fields for fields in files if name in fields]
    expected = {b"ftxt", f"D{info.st_dev:#x}".encode(), f"i{info.st_ino}".encode()}
    if len(matches) != 1 or not expected <= matches[0]:
        return False

    # CS_OPS_CDHASH reads the kernel's signing hash of the *main executable*.
    # A secondary text mapping alone cannot supply this independent observation.
    signing_hash = ctypes.create_string_buffer(20)
    if ctypes.CDLL(None).csops(pid, 5, signing_hash, len(signing_hash)) != 0:
        return False
    signature = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=4", image],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10, check=True,
    )
    return re.findall(rb"^CDHash=([0-9a-f]{40})$", signature.stderr, re.MULTILINE) == [signing_hash.raw.hex().encode()]


def provider_sha256(pid):
    if sys.platform == "linux":
        image = Path("/proc") / str(pid) / "exe"
    elif sys.platform == "darwin":
        image = darwin_image(pid)
    else:
        raise ValueError("unsupported native provider platform")
    with os.fdopen(os.open(image, os.O_RDONLY | os.O_NONBLOCK), "rb") as executable:
        before = os.fstat(executable.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("expected a regular provider executable")
        digest = stream_digest(executable)
        if sys.platform == "darwin" and (not mapped_on_darwin(pid, image, before) or darwin_image(pid) != image):
            raise ValueError("provider executable differs from its mapped file")
        after = os.fstat(executable.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns) or not os.path.samestat(after, image.stat()):
            raise ValueError("provider executable changed during measurement")
    return digest
