#!/usr/bin/env python3
"""Lock this process in, then become the browser that takes a picture of a page.

``page_picture.py`` starts it in a systemd service of its own, which has no sockets, a memory limit and an end.
Here comes what that service can't give without root: which files may be opened. Landlock, which every child keeps:

- to read: the browser's folder and the system's libraries and fonts;
- to write: the one empty folder that the service made for this run;
- ``/proc``, where the kernel keeps the memory and the environment of every process outside this one's domain to itself,
  but not its command line.

So no home, no project, no key and no settings file can be opened, whatever the page makes the browser do. ``refuse`` adds
the few calls that the service can only allow or refuse whole. The browser's own sandbox for the page comes on top; nothing
here turns it off. Where the kernel can't do this, or the service came without its limits (``limited``), there is no picture.

    page-browser.py BROWSER SCRATCH MEMORY ARGUMENT...

It speaks the browser's own protocol over its standard input and output. Standard library only, Linux only.
"""
import ctypes
import errno
import os
import platform
import socket
import sys

#: The same numbers on x86-64 and on 64-bit ARM.
CREATE, ADD, RESTRICT = 444, 445, 446
NO_NEW_PRIVS = 38
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1, 2, 4, 8
#: Every right on files up to ABI 3, which came with Linux 6.2.
ABI, ALL = 3, (1 << 15) - 1
READ = READ_FILE | READ_DIR
#: What a rule on a file, not a folder, may name.
ON_FILES = EXECUTE | WRITE_FILE | READ_FILE | 1 << 14
READS = ("/usr", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/localtime", "/sys/devices/system/cpu")
DEVICES = ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random")
#: The libraries and fonts that came with the browser, in its own folder. What a page calls its fonts leads to these.
SYSTEM = "system/usr"
FONTS = {"sans-serif": "Liberation Sans", "serif": "Liberation Serif", "monospace": "Liberation Mono", "system-ui": "Liberation Sans",
         "Arial": "Liberation Sans", "Helvetica": "Liberation Sans", "Times New Roman": "Liberation Serif", "Courier New": "Liberation Mono"}


def limited(memory):
    """Did the service come with its limits? systemd starts it without those that the computer can't give."""
    try:
        socket.socket(socket.AF_UNIX).close()
    except PermissionError:
        pass
    else:
        raise OSError("the service may open sockets")
    with open("/proc/self/cgroup") as own:
        group = next(line.rstrip("\n")[3:] for line in own if line.startswith("0::"))
    for name, right in (("memory.max", memory.__eq__), ("memory.swap.max", "0".__eq__), ("pids.max", str.isdigit)):
        with open(f"/sys/fs/cgroup{group}/{name}") as value:
            if not right(value.read().strip()):
                raise OSError("the service has no " + name)


def refuse():
    """The calls that depend on what they are asked: a pair of sockets that can also send to somebody else's, a signal
    through a file, another process's limits, and the newest ways to change a file, which systemd may not know by name."""
    lib = ctypes.CDLL("libseccomp.so.2")

    class Is(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("how", ctypes.c_int), ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_load.argtypes = (ctypes.c_void_p,)
    lib.seccomp_rule_add_array.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Is))
    rules, no, low = lib.seccomp_init(0x7FFF0000), 0x00050000 | errno.EPERM, 0xFFFFFFFF
    other, same = 1, 7  # SCMP_CMP_NE, SCMP_CMP_MASKED_EQ
    asked = [(b"socketpair", Is(0, other, socket.AF_UNIX, 0)), (b"prlimit64", Is(0, other, 0, 0))]
    asked += [(b"socketpair", Is(1, same, 0xF, kind)) for kind in range(16) if kind not in (socket.SOCK_STREAM, socket.SOCK_SEQPACKET)]
    asked += [(b"fcntl", Is(1, same, low, how)) for how in (8, 15)]  # F_SETOWN, F_SETOWN_EX
    asked += [(b"ioctl", Is(1, same, low, how)) for how in (0x8901, 0x8902)]  # FIOSETOWN, SIOCSPGRP
    fails = not rules
    for name, when in asked:
        fails = fails or lib.seccomp_rule_add_array(rules, no, lib.seccomp_syscall_resolve_name(name), 1, ctypes.byref(when))
    for number in (452, 463, 466, 469):  # fchmodat2, setxattrat, removexattrat, file_setattr
        fails = fails or lib.seccomp_rule_add_array(rules, no, number, 0, None)
    if fails or lib.seccomp_load(rules):
        raise OSError("the call rules did not apply")


def confine(browser, scratch):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    known = libc.syscall(CREATE, None, ctypes.c_size_t(0), 1) if platform.system() == "Linux" else 0
    if known < ABI:
        raise OSError("this kernel can't limit which files the browser opens")
    # struct landlock_ruleset_attr: files, then TCP ports (ABI 4), then sockets without a file and signals (ABI 6), of
    # which every one that no rule below allows is refused.
    handled = (ctypes.c_uint64 * 3)(ALL, 3, 3)
    rules = libc.syscall(CREATE, ctypes.byref(handled), ctypes.c_size_t(24 if known >= 6 else 16 if known >= 4 else 8), 0)
    if rules < 0:
        raise OSError("no file rules")

    def allow(path, rights):
        try:
            at = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        try:
            if not os.path.isdir(path):
                rights &= ON_FILES
            # struct landlock_path_beneath_attr is packed: 8 bytes of rights, 4 of the open path.
            rule = (ctypes.c_char * 12).from_buffer_copy(rights.to_bytes(8, sys.byteorder) + at.to_bytes(4, sys.byteorder))
            if libc.syscall(ADD, rules, 1, ctypes.byref(rule), 0):
                raise OSError("a file rule was refused")
        finally:
            os.close(at)

    allow(os.path.dirname(browser), READ | EXECUTE)
    for path in READS:
        allow(path, READ | EXECUTE if path in ("/usr", "/lib", "/lib64") else READ)
    # The browser's own sandbox begins with a process that writes who it is there (uid_map).
    allow("/proc", READ | WRITE_FILE)
    for path in DEVICES:
        allow(path, READ_FILE | WRITE_FILE)
    allow(scratch, ALL & ~EXECUTE)
    if libc.prctl(NO_NEW_PRIVS, 1, 0, 0, 0) or libc.syscall(RESTRICT, rules, 0):
        raise OSError("the file rules did not apply")
    os.close(rules)


def fonts(folder, scratch):
    names = "".join(f"<alias binding='same'><family>{name}</family><prefer><family>{font}</family></prefer></alias>" for name, font in FONTS.items())
    path = os.path.join(scratch, "fonts.conf")
    with open(path, "x") as out:
        out.write("<?xml version='1.0'?><!DOCTYPE fontconfig SYSTEM 'fonts.dtd'><fontconfig>"
                  f"<dir>{folder}/share/fonts</dir><dir>/usr/share/fonts</dir><cachedir>{scratch}/fonts</cachedir>{names}</fontconfig>")
    return path


def main():
    browser, scratch, memory, *arguments = sys.argv[1:]
    limited(memory)
    confine(browser, scratch)
    refuse()
    # The browser reads its protocol from 3 and writes it to 4.
    os.dup2(0, 3)
    os.dup2(1, 4)
    nothing = os.open("/dev/null", os.O_RDWR)
    os.dup2(nothing, 0)
    os.dup2(nothing, 1)
    own = os.path.join(os.path.dirname(browser), SYSTEM)
    os.execve(browser, [browser, *arguments], {
        "HOME": scratch, "TMPDIR": scratch, "XDG_CACHE_HOME": scratch, "XDG_CONFIG_HOME": scratch, "LANG": "C.UTF-8",
        "PATH": "/usr/bin:/bin", "LD_LIBRARY_PATH": f"{own}/lib/{platform.machine()}-linux-gnu", "FONTCONFIG_FILE": fonts(own, scratch)})


if __name__ == "__main__":
    main()
