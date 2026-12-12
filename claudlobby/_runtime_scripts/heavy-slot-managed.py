"""Private Linux network and managed Chromium for an explicit script render (#3214).

The child namespace owns a loopback proxy listener. It passes that socket to
the keeper, which relays the bytes to the existing origin-filtering proxy.
Chromium and the caller inherit neither the control socket nor any socket
in the host network. The installed Chromium needs local Unix sockets for its
profile. The caller is filtered before it starts, including access to Unix
socket inodes from the mounted project. A private relay observes the CDP upgrade.
"""

from __future__ import annotations

import array
import asyncio
import ctypes
import errno
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import tempfile
from pathlib import Path
from typing import Callable, List, Optional

SETUP_SECONDS = 15
CONNECT_SECONDS = 60
MAX_CONNECTIONS = 32
TCP_CHUNK = 32 * 1024
CONTROL = "/run/heavy-slot-control"
ADAPTER = "/run/heavy-slot-managed.py"
PRIVATE_HOME = "/run/heavy-slot-home"
CDP_ENV = "HEAVY_SLOT_CDP_ENDPOINT"
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
FIXED_RUNTIME_DIRS = ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/etc/fonts",
                      "/etc/ssl/certs", "/etc/chromium", "/etc/chromium.d")


class ManagedRenderError(Exception):
    """The script could not be started safely or did not connect to CDP."""


class Relay:
    """A bounded, byte-transparent TCP forwarder with an optional reply observer."""

    def __init__(self, destination, upgraded: Optional[asyncio.Event] = None):
        self.destination = destination
        self.upgraded = upgraded
        self.connections = 0

    async def _pipe(self, reader, writer, observe=False):
        first_line = bytearray()
        while True:
            data = await reader.read(TCP_CHUNK)
            if not data:
                if writer.can_write_eof():
                    writer.write_eof()
                return
            if observe:
                first_line.extend(data[:128 - len(first_line)])
                line, end, _ = first_line.partition(b"\r\n")
                if end or len(first_line) == 128:
                    observe = False
                    if re.fullmatch(rb"HTTP/1\.[01] 101(?: .*)?", line):
                        self.upgraded.set()
            writer.write(data)
            await writer.drain()

    async def forward(self, reader, writer):
        if self.connections >= MAX_CONNECTIONS:
            writer.close()
            return
        self.connections += 1
        peer = None
        pipes = []
        try:
            upstream, peer = await asyncio.wait_for(
                asyncio.open_connection(*self.destination), SETUP_SECONDS)
            pipes = [
                asyncio.create_task(self._pipe(reader, peer)),
                asyncio.create_task(self._pipe(upstream, writer, self.upgraded is not None)),
            ]
            await asyncio.gather(*pipes)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for pipe in pipes:
                pipe.cancel()
            writer.close()
            if peer is not None:
                peer.close()
            self.connections -= 1


def _socket_message(sock):
    """Receive one control packet and at most one non-inheritable descriptor."""
    descriptors = array.array("i")
    msg, ancillary, flags, _ = sock.recvmsg(
        1024, socket.CMSG_SPACE(descriptors.itemsize), socket.MSG_CMSG_CLOEXEC)
    for level, kind, data in ancillary:
        if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
            descriptors.frombytes(data[:len(data) - len(data) % descriptors.itemsize])
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(descriptors) > 1:
        for fd in descriptors:
            os.close(fd)
        raise ManagedRenderError("invalid namespace control packet")
    return msg, descriptors[0] if descriptors else None


def _find_executable(name: str) -> Path:
    found = shutil.which(name)
    if found is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    return Path(os.path.abspath(found))


def _sandbox_argv(browser, script, proxy_host, proxy_port, control_path):
    """Mount system libraries and the caller's working project, with fresh IPC paths."""
    bwrap = shutil.which("bwrap", path=SYSTEM_PATH)
    if bwrap is None:
        raise ManagedRenderError("managed script renders require bubblewrap (bwrap)")
    work = Path.cwd().resolve()
    if len(work.parts) <= 2 or work == Path.home().resolve() or work.parts[1] in (
            "bin", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "usr"):
        raise ManagedRenderError("run the script render from a dedicated project directory")
    if browser[0] != "/usr/bin/chromium" or not os.access(browser[0], os.X_OK):
        raise ManagedRenderError("managed script renders require /usr/bin/chromium")
    script_exe = _find_executable(script[0])
    base = [bwrap, "--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc",
            "--unshare-uts", "--die-with-parent", "--new-session", "--clearenv",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
            "--tmpfs", "/tmp", "--tmpfs", "/run", "--dir", PRIVATE_HOME]
    for path in FIXED_RUNTIME_DIRS:
        base += ["--ro-bind-try", path, path]
    base += ["--bind", str(work), str(work)]
    visible = (*FIXED_RUNTIME_DIRS, work)
    if not any(script_exe.is_relative_to(root) for root in visible):
        # An external interpreter such as Node from nvm may be a single binary.
        private_command = Path("/run/heavy-slot-command") / script_exe.name
        base += ["--ro-bind", str(script_exe.resolve(strict=True)), str(private_command)]
        script_exe = private_command
    base += ["--ro-bind", str(Path(__file__).resolve()), ADAPTER,
             "--ro-bind", str(control_path), CONTROL,
             "--chdir", str(work), "--setenv", "HOME", PRIVATE_HOME,
             "--setenv", "PATH", SYSTEM_PATH, "--setenv", "TMPDIR", "/tmp",
             "--setenv", "LANG", "C.UTF-8"]
    if "HEAVY_SLOT_PAGE" in os.environ:
        base += ["--setenv", "HEAVY_SLOT_PAGE", os.environ["HEAVY_SLOT_PAGE"]]
    base += ["--", "/usr/bin/python3", "-I", ADAPTER]
    config = json.dumps([proxy_host, proxy_port, browser, [str(script_exe), *script[1:]]])
    return base + [config]


async def _control_loop(control, report_started, pid):
    loop = asyncio.get_running_loop()
    started = False
    while message := await loop.sock_recv(control, 1024):
        if message == b"started" and not started:
            started = True
            report_started(pid)
        elif message.startswith(b"exit:") and started:
            return int(message[5:])
        elif message.startswith(b"error:"):
            raise ManagedRenderError(message[6:].decode(errors="replace"))
        else:
            raise ManagedRenderError("invalid namespace control message")
    raise ManagedRenderError("the namespace ended without reporting the script's result")


async def _run_managed(browser, script, host, port, report_started):
    loop = asyncio.get_running_loop()
    with tempfile.TemporaryDirectory(prefix="heavy-render-", dir="/tmp") as tmp:
        control_path = Path(tmp) / "control"
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control_listener:
            control_listener.bind(str(control_path))
            control_listener.listen(1)
            control_listener.setblocking(False)
            argv = _sandbox_argv(browser, script, host, port, control_path)
            child = await asyncio.create_subprocess_exec(*argv)
            accepted = asyncio.create_task(loop.sock_accept(control_listener))
            exited = asyncio.create_task(child.wait())
            try:
                await asyncio.wait({accepted, exited}, timeout=SETUP_SECONDS,
                                   return_when=asyncio.FIRST_COMPLETED)
                if not accepted.done():
                    raise ManagedRenderError("bubblewrap did not start a private script namespace")
                control, _ = accepted.result()
                control_listener.close()
                with control:
                    control.setblocking(True)
                    control.settimeout(SETUP_SECONDS)
                    message, fd = await loop.run_in_executor(None, _socket_message, control)
                    if message.startswith(b"error:") and fd is None:
                        raise ManagedRenderError(message[6:].decode(errors="replace"))
                    offline = host is None and port is None
                    if offline:
                        if message != b"offline" or fd is not None:
                            if fd is not None:
                                os.close(fd)
                            raise ManagedRenderError("unexpected proxy for an offline render")
                        control.setblocking(False)
                        await loop.sock_sendall(control, b"ready")
                        result = await _control_loop(control, report_started, child.pid)
                    else:
                        if message != b"listener" or fd is None:
                            if fd is not None:
                                os.close(fd)
                            raise ManagedRenderError("the namespace did not start its loopback proxy")
                        with socket.socket(fileno=fd) as listener:
                            relay = Relay((host, port))
                            proxy = await asyncio.start_server(relay.forward, sock=listener)
                            async with proxy:
                                control.setblocking(False)
                                await loop.sock_sendall(control, b"ready")
                                result = await _control_loop(control, report_started, child.pid)
                if await asyncio.wait_for(asyncio.shield(exited), 2) != 0:
                    raise ManagedRenderError("the private script namespace failed to shut down")
                return result
            finally:
                accepted.cancel()
                if not exited.done():
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(asyncio.shield(exited), 2)
                    except asyncio.TimeoutError:
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        await exited


def run_managed(browser_argv: List[str], script_argv: List[str], proxy_host: Optional[str],
                proxy_port: Optional[int], report_started: Callable[[int], None]) -> int:
    """Start Chromium and the render script in one loopback-only namespace."""
    if (proxy_host is None) != (proxy_port is None):
        raise ManagedRenderError("the private proxy requires both a host and a port")
    if proxy_host is not None:
        try:
            local = ipaddress.IPv4Address(proxy_host).is_loopback
        except ipaddress.AddressValueError:
            local = False
        if not local or not isinstance(proxy_port, int) or not 0 < proxy_port <= 65535:
            raise ManagedRenderError("the private proxy must use an IPv4 loopback address and port")
    try:
        return asyncio.run(_run_managed(browser_argv, script_argv, proxy_host, proxy_port,
                                        report_started))
    except asyncio.TimeoutError as exc:
        raise ManagedRenderError("the private network did not start or stop in time") from exc


def _block_host_ipc():
    """Limit new sockets to this network namespace, keeping local socketpair IPC.

    The mount namespace hides normal host IPC paths, but a Unix socket could
    also live in the writable project. Only the trusted adapter opens its
    control socket, before applying this inherited filter. io_uring can issue
    operations without entering the corresponding ordinary syscall filter.
    """
    try:
        seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    except OSError as exc:
        raise ManagedRenderError("managed script renders require libseccomp.so.2") from exc
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)

    class Comparison(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]

    seccomp.seccomp_rule_add_array.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                               ctypes.c_uint, ctypes.POINTER(Comparison))
    rules = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not rules:
        raise ManagedRenderError("libseccomp could not start the private IPC filter")
    deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
    # For normal Linux IP traffic, socket() needs only IPv4 or IPv6. Allow
    # netlink for libc/Chromium interfaces queries, which are namespaced too.
    compare = [Comparison(0, 2, socket.AF_INET, 0),  # SCMP_CMP_LT
               Comparison(0, 6, socket.AF_NETLINK, 0)]  # SCMP_CMP_GT
    compare.extend(Comparison(0, 4, family, 0)  # SCMP_CMP_EQ
                   for family in range(socket.AF_INET + 1, socket.AF_NETLINK)
                   if family != socket.AF_INET6)
    try:
        new_socket = seccomp.seccomp_syscall_resolve_name(b"socket")
        restricted = [seccomp.seccomp_syscall_resolve_name(name) for name in (
            b"io_uring_setup", b"ptrace", b"process_vm_writev", b"pidfd_getfd")]
        if (new_socket < 0 or any(number < 0 for number in restricted)
                or any(seccomp.seccomp_rule_add_array(rules, deny, new_socket, 1,
                                                       ctypes.byref(rule)) != 0
                       for rule in compare)
                or any(seccomp.seccomp_rule_add_array(rules, deny, number, 0, None) != 0
                       for number in restricted)
                or seccomp.seccomp_load(rules) != 0):
            raise ManagedRenderError("libseccomp could not apply the private IPC filter")
    finally:
        seccomp.seccomp_release(rules)


def _open_private_proxy(control, host, port):
    if host is None and port is None:
        control.send(b"offline")
    else:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind((host, port))
            listener.listen(MAX_CONNECTIONS)
            control.sendmsg([b"listener"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                            array.array("i", [listener.fileno()]))])
    if control.recv(32) != b"ready":
        raise ManagedRenderError("the keeper did not start the private proxy")


async def _cdp_address(browser, profile):
    """Chromium writes its ephemeral debugging port and browser path once listening."""
    deadline = asyncio.get_running_loop().time() + SETUP_SECONDS
    active = profile / "DevToolsActivePort"
    while asyncio.get_running_loop().time() < deadline:
        if browser.returncode is not None:
            raise ManagedRenderError("Chromium exited before opening its private DevTools endpoint")
        try:
            port, path = active.read_text().splitlines()
            if 0 < int(port) < 65536 and re.fullmatch(r"/devtools/browser/[a-f0-9-]+", path):
                return int(port), path
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.05)
    raise ManagedRenderError("Chromium did not open its private DevTools endpoint in time")


async def _stop_process(process):
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 2)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def _inside_run(control, browser_argv, script_argv, prepare_script=None):
    profile = Path(tempfile.mkdtemp(prefix="chromium-profile-"))
    browser = await asyncio.create_subprocess_exec(
        *browser_argv, "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
        f"--user-data-dir={profile}", stdin=asyncio.subprocess.DEVNULL)
    try:
        port, path = await _cdp_address(browser, profile)
        upgraded = asyncio.Event()
        relay = Relay(("127.0.0.1", port), upgraded)
        server = await asyncio.start_server(relay.forward, "127.0.0.1", 0)
        async with server:
            relay_port = server.sockets[0].getsockname()[1]
            env = dict(os.environ, **{CDP_ENV: f"ws://127.0.0.1:{relay_port}{path}"})
            if prepare_script is not None:
                prepare_script()
            script = await asyncio.create_subprocess_exec(
                *script_argv, env=env, stdin=asyncio.subprocess.DEVNULL)
            control.send(b"started")
            connected = asyncio.create_task(upgraded.wait())
            exited = asyncio.create_task(script.wait())
            try:
                await asyncio.wait({connected, exited}, timeout=CONNECT_SECONDS,
                                   return_when=asyncio.FIRST_COMPLETED)
                if not upgraded.is_set():
                    limit = "" if exited.done() else f" within {CONNECT_SECONDS} s"
                    raise ManagedRenderError(
                        f"the script did not connect to managed Chromium over CDP{limit}")
                return await exited
            finally:
                connected.cancel()
                await _stop_process(script)
    finally:
        await _stop_process(browser)


def _inside(config):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control:
        control.settimeout(SETUP_SECONDS)
        control.connect(CONTROL)
        try:
            # The script shares our mapped UID. Keep its /proc access from
            # exposing the existing control socket before starting it.
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
                raise ManagedRenderError("could not protect the private namespace control socket")
            host, port, browser, script = json.loads(config)
            _open_private_proxy(control, host, port)
            status = asyncio.run(_inside_run(control, browser, script, _block_host_ipc))
            control.send(f"exit:{status}".encode())
        except ManagedRenderError as exc:
            control.send(("error:" + str(exc)).encode(errors="replace")[:1024])
            return 1
        except OSError as exc:
            reason = os.strerror(exc.errno) if exc.errno else "operating system refused the operation"
            control.send(("error:private render setup failed: " + reason).encode())
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(_inside(sys.argv[1]))
