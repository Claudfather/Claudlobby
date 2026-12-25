"""Explicit private Unix-socket owner server, intended only behind Tailscale Serve.

This does not configure Serve, initialize authority, choose an identity or add
message grants. Other processes with the owner's OS privileges are outside the
boundary; other users cannot connect to the private socket. There is no TCP
fallback, even if the local Tailscale daemon cannot reach this socket.
"""

from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import signal
import select
import sys
import threading
import time


class OwnerServerConfigurationError(ValueError):
    """Actionable local configuration refusal, never a browser response."""


class OwnerServerStartupError(RuntimeError):
    """The server run ended before completing startup."""


@contextmanager
def _parent_liveness(descriptor, stop):
    """An inherited read-only pipe owns no PID and can only request drain."""
    if descriptor is None:
        yield
        return
    try:
        info = os.fstat(descriptor)
        if (type(descriptor) is not int or descriptor < 3 or not stat.S_ISFIFO(info.st_mode)
                or fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
            raise ValueError
    except (OSError, ValueError, TypeError):
        raise OwnerServerConfigurationError("owner parent liveness requires an inherited read-only pipe") from None
    done, finish = os.pipe()
    def watch():
        # Any data is a protocol violation and closes admission too. The guide
        # holds only the write end, without ever writing a heartbeat or PID.
        readable = select.select([descriptor, done], [], [])[0]
        if descriptor in readable:
            stop()
    thread = threading.Thread(target=watch, name="owner-parent-liveness")
    thread.start()
    try:
        yield
    finally:
        os.close(finish)
        thread.join()
        os.close(done)
        os.close(descriptor)


def _private_directory(path: Path):
    try:
        info = path.lstat()
    except OSError as exc:
        raise OwnerServerConfigurationError("owner socket requires an existing owner-only directory") from exc
    if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid()):
        raise OwnerServerConfigurationError("owner socket requires an existing owner-only directory")
    return info.st_dev, info.st_ino


def _record_names(recorded, identity):
    """Whether a lock record's ``[st_dev, st_ino]`` pair, written by an earlier run, still names ``identity``.

    The record outlives the boot that wrote it. Inodes persist with the file; ``st_dev`` does not, because macOS
    assigns a volume's device number when it mounts it, so after a reboot a recorded socket keeps its inodes but not
    its device (#3488). Only the inode decides. The owner-only directory, the owner and mode checks, and the
    refused-connection probe still keep a foreign or live socket out.
    """
    return identity is not None and recorded[1] == identity[1]


_RECORD_BYTES = 512  # every private record beside the socket is at most this long


def _private_file(path: Path, flags, refusal):
    """Open ``path`` (never through a link) as a private regular file of this user, or refuse with ``refusal``."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_size > _RECORD_BYTES):
            raise OwnerServerConfigurationError(refusal)
    except BaseException:
        os.close(fd)
        raise
    return fd, info


@contextmanager
def _listener_lease(path: Path, parent_identity, *, create=True):
    # Never unlink the lock: a second inode would permit two simultaneous owners.
    lock_path = path.with_name(path.name + ".lock")
    fd, info = _private_file(lock_path, os.O_RDWR | (os.O_CREAT if create else 0),
                             "owner socket lock is not a private regular file")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OwnerServerConfigurationError("owner socket already has a running server") from None
        current = lock_path.lstat()
        if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or _private_directory(path.parent) != parent_identity):
            raise OwnerServerConfigurationError("owner socket lock changed during acquisition")
        raw = os.read(fd, _RECORD_BYTES + 1)
        try:
            previous = json.loads(raw) if raw else None
            # Only our exact encoding is accepted, including no duplicate keys.
            if raw and json.dumps(previous).encode() != raw:
                raise ValueError()
            if previous is not None and (not isinstance(previous, dict)
                    or set(previous) != {"version", "parent", "socket"}
                    or type(previous["version"]) is not int or previous["version"] != 1
                    or any(not isinstance(previous[key], list) or len(previous[key]) != 2
                           or any(type(value) is not int or value < 0 for value in previous[key])
                           for key in ("parent", "socket"))):
                raise ValueError()
        except (ValueError, UnicodeError):
            raise OwnerServerConfigurationError("owner socket lock record is invalid; inspect it locally") from None
        yield fd, previous
    finally:
        os.close(fd)


def _reclaim_listener(path: Path, previous, parent_identity, *, remove=True):
    info = path.lstat()
    identity = info.st_dev, info.st_ino
    if (not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid() or previous is None
            or not _record_names(previous["socket"], identity)
            or not _record_names(previous["parent"], parent_identity)):
        raise OwnerServerConfigurationError("owner socket path exists; inspect the previous server")
    # A legacy or noncooperating live server must also be preserved. Only a
    # definite refused connection permits reclaiming our recorded socket.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except OSError as exc:
            if exc.errno != errno.ECONNREFUSED:
                raise OwnerServerConfigurationError("owner socket liveness is uncertain; inspect the previous server") from None
        else:
            raise OwnerServerConfigurationError("owner socket already has a running server")
    current = path.lstat()
    if ((current.st_dev, current.st_ino) != identity or not stat.S_ISSOCK(current.st_mode)
            or stat.S_IMODE(current.st_mode) != 0o600 or current.st_uid != os.geteuid()
            or _private_directory(path.parent) != parent_identity):
        raise OwnerServerConfigurationError("owner socket changed during recovery")
    if remove:
        path.unlink()


def check_listener_available(path: Path):
    """Noncreating activation preflight; startup repeats ownership and liveness."""
    identity = _private_directory(path.parent)
    if not os.path.lexists(path.with_name(path.name + ".lock")):
        if os.path.lexists(path):
            raise OwnerServerConfigurationError("owner socket is unrecorded; inspect it locally")
        return
    with _listener_lease(path, identity, create=False) as (_, previous):
        if os.path.lexists(path):
            _reclaim_listener(path, previous, identity, remove=False)


# The typed browser guide serving Preview and Launch holds <socket>.guide: its approval's generation and a random
# token, under an exclusive lock that ends with the process. A guide started again for the same approval writes
# <socket>.guide-stop naming that token (host_owner_setup._take_over_orphan); the holder then stops as a cancel does.
# A record nobody holds names nobody, a request for an old token stops nobody, and a file that is not private, or one
# outside an owner-only directory, is ignored.
def _guide_file(path: Path, suffix, flags):
    _private_directory(path.parent)
    return _private_file(path.with_name(path.name + suffix), flags,
                         "owner setup guide record is not a private regular file")[0]


def _replace_bytes(fd, data):
    os.ftruncate(fd, 0)
    if os.pwrite(fd, data, 0) != len(data):
        raise OwnerServerConfigurationError("owner setup guide record could not be written")


def _stop_request(token):
    return json.dumps({"version": 1, "token": token}).encode()


@contextmanager
def guide_record(path: Path, generation: str):
    """Hold this guide's record while it serves Preview and Launch; yields the token a stop request names."""
    fd = _guide_file(path, ".guide", os.O_RDWR | os.O_CREAT)
    try:
        # A reopen's held_guide takes a shared lock for a moment; retry past it briefly, so this guide is not left
        # without a record (and so never taken over) by a probe that happened to land on the same instant.
        deadline = time.monotonic() + 0.2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OwnerServerConfigurationError("owner setup guide record is held by another guide") from None
                time.sleep(0.01)
        token = secrets.token_hex(16)
        _replace_bytes(fd, json.dumps({"version": 1, "generation": generation, "token": token}).encode())
        yield token
    finally:
        os.close(fd)


def held_guide(path: Path):
    """``(generation, token)`` of the live guide holding the record, else None (none holds it, or it is not ours)."""
    try:
        fd = _guide_file(path, ".guide", os.O_RDONLY)
    except (OSError, OwnerServerConfigurationError):
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None  # no live guide holds it; closing releases this lock
        except BlockingIOError:
            pass
        raw = os.pread(fd, _RECORD_BYTES + 1, 0)
        value = json.loads(raw)
        if (json.dumps(value).encode() != raw or not isinstance(value, dict)
                or set(value) != {"version", "generation", "token"} or type(value["version"]) is not int
                or value["version"] != 1 or any(type(value[key]) is not str for key in ("generation", "token"))):
            return None
        return value["generation"], value["token"]
    except (OSError, ValueError, UnicodeError):
        return None
    finally:
        os.close(fd)


def request_guide_stop(path: Path, token: str):
    """Ask the guide whose record holds ``token`` to stop; it reads this between its waits."""
    fd = _guide_file(path, ".guide-stop", os.O_WRONLY | os.O_CREAT)
    try:
        _replace_bytes(fd, _stop_request(token))
    finally:
        os.close(fd)


def withdraw_guide_stop(path: Path):
    try:
        _private_directory(path.parent)
        path.with_name(path.name + ".guide-stop").unlink()
    except (FileNotFoundError, OwnerServerConfigurationError):
        pass


def guide_stop_requested(path: Path, token: str):
    try:
        fd = _guide_file(path, ".guide-stop", os.O_RDONLY)
    except (OSError, OwnerServerConfigurationError):
        return False
    try:
        return os.pread(fd, _RECORD_BYTES + 1, 0) == _stop_request(token)
    except OSError:
        return False
    finally:
        os.close(fd)


@contextmanager
def private_listener(path: Path):
    """Recover only our recorded dead socket while holding its private lease."""
    path = Path(path)
    if not path.is_absolute():
        raise OwnerServerConfigurationError("owner socket path must be absolute")
    parent_identity = _private_directory(path.parent)
    with _listener_lease(path, parent_identity) as (lease, previous):
        if os.path.lexists(path):
            _reclaim_listener(path, previous, parent_identity)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        identity = None
        try:
            listener.bind(str(path))
            info = path.lstat()
            identity = info.st_dev, info.st_ino
            if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
                    or _private_directory(path.parent) != parent_identity):
                raise OwnerServerConfigurationError("owner socket changed during creation")
            path.chmod(0o600)
            record = json.dumps({"version": 1, "parent": parent_identity, "socket": identity}).encode()
            os.lseek(lease, 0, os.SEEK_SET)
            os.ftruncate(lease, 0)
            if os.write(lease, record) != len(record):
                raise OwnerServerConfigurationError("owner socket ownership could not be recorded")
            os.fsync(lease)
            listener.listen(32)
            yield listener
        finally:
            listener.close()
            if identity is not None:
                try:
                    info = path.lstat()
                    if (info.st_dev, info.st_ino) == identity and stat.S_ISSOCK(info.st_mode):
                        path.unlink()
                except FileNotFoundError:
                    pass
                os.ftruncate(lease, 0)
                os.fsync(lease)


async def _until_stopped(lookup):
    """What ``lookup`` gives, where a first stop cancels it at its next wait instead of breaking in where it is,
    so a process that is being started is still taken over and ended. A second stop breaks in."""
    import asyncio

    loop, task, asked = asyncio.get_running_loop(), asyncio.current_task(), []

    def stop(signum, frame):
        if asked:
            raise KeyboardInterrupt
        asked.append(signum)
        task.cancel()
        loop.call_soon_threadsafe(lambda: None)  # wakes a loop that is waiting, as asyncio's own Ctrl-C does

    previous = {each: signal.signal(each, stop) for each in (signal.SIGTERM, signal.SIGINT)}
    answer, failed = None, None
    try:
        answer = await lookup()
    except Exception as error:
        failed = error
    finally:
        for each, handler in previous.items():
            signal.signal(each, handler)
    if asked:
        raise asyncio.CancelledError  # it ended as the stop came: no wait was left to cancel it at
    if failed is not None:
        raise failed
    return answer


def _wait_for_own_origin(verifier):
    """This computer's own address on Tailscale, as its native client tells it.

    Waits while there is none: after a boot Tailscale can still be starting, and one that is signed out stays so
    until a person signs in. Ending instead would only have the service manager start this again every few seconds.
    None when it is stopped meanwhile, with a lookup under way ended too.
    """
    import asyncio

    from .owner_access import AccessDenied, AccessUnavailable
    from .owner_ingress import own_origin

    delay, said = 2, None
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        while True:
            try:
                origin = own_origin(asyncio.run(_until_stopped(verifier.server_status)))
                reason = "Tailscale is signed out, offline or gives this computer no .ts.net name"
            except AccessDenied:
                origin, reason = None, "Tailscale uses another control server"
            except AccessUnavailable:
                origin, reason = None, "Tailscale does not answer"
            if origin is not None:
                return origin
            if reason != said:
                print(f"Waiting for this computer's name on Tailscale: {reason}.", file=sys.stderr, flush=True)
                said = reason
            time.sleep(delay)
            delay = min(2 * delay, 30)
    except (KeyboardInterrupt, asyncio.CancelledError):
        return None
    finally:
        signal.signal(signal.SIGTERM, previous)


#: A request for another name asks Tailscale again at most this often, whoever sends it: the caller is not known yet.
_NAME_LOOK_S = 10


def _serve_authority_app(app, authority: str, other_name=None):
    """Restore Serve's external Host only for its exact private Unix proxy tuple.

    ``other_name`` is told when that tuple names another host. The request is refused all the same.
    """
    from .owner_browser import _response

    authority = authority.encode("ascii")

    async def admitted(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        headers = scope.get("headers", ())
        host = [value for key, value in headers if key.lower() == b"host"]
        forwarded_host = [value for key, value in headers if key.lower() == b"x-forwarded-host"]
        forwarded_proto = [value for key, value in headers if key.lower() == b"x-forwarded-proto"]
        refused = (scope.get("client", object()) is not None
                   or any(key.lower() == b"tailscale-funnel-request" for key, _ in headers))
        if forwarded_host or forwarded_proto:
            refused = refused or host != [b"localhost"] or len(forwarded_host) != 1 or forwarded_proto != [b"https"]
            if not refused and forwarded_host != [authority]:
                refused = True
                if other_name is not None:
                    await other_name()
            if not refused:
                scope = {**scope, "headers": [
                    (key, authority if key.lower() == b"host" else value)
                    for key, value in headers]}
        if refused:
            await _response({"state": "denied"}, 403)(scope, receive, send)
            return
        await app(scope, receive, send)

    return admitted


def serve(root: Path, *, origin: str | None, tailscale_binary: Path, socket_path: Path | None = None,
          tailscale_socket: Path | None = None,
          package=None, workspace_issuer=None, workspace_origin=None, pairing_origin=None,
          parent_liveness_fd=None):
    """Foreground server; caller explicitly selects root and local authority.

    Without ``origin`` it serves this computer's own name on Tailscale, and ends when that name changes.
    """
    import uvicorn

    from .owner_access import AccessDenied, AccessUnavailable, OwnerAccess
    from .owner_browser import _origin, create_owner_browser_app
    from .owner_ingress import ServePrincipalVerifier, own_origin
    from .owner_source import inspect_owner_setup, fresh_owner_setup
    from .view import begin_shutdown

    if pairing_origin is not None and (workspace_issuer is not None or workspace_origin is not None):
        raise OwnerServerConfigurationError("pairing mode cannot include workspace bootstrap")
    named = origin is not None
    if not named and (pairing_origin is not None or parent_liveness_fd is not None):
        raise OwnerServerConfigurationError("a guided owner server requires its exact origin")
    OwnerAccess(root).current_grant()  # validate existing authority, no initialization
    inspect_owner_setup(root)  # Bound recorder, or strictly pre-activation owner-only state.
    try:
        workspace_bootstrap = None
        if workspace_issuer is not None or workspace_origin is not None:
            from .owner_workspace_http import WorkspaceBootstrapConfig
            workspace_bootstrap = WorkspaceBootstrapConfig(workspace_issuer, workspace_origin)
        verifier = ServePrincipalVerifier(tailscale_binary=Path(tailscale_binary),
                                          tailscale_socket=tailscale_socket)
        if not named:
            origin = _wait_for_own_origin(verifier)
            if origin is None:
                return
            inspect_owner_setup(root)  # again: the wait can be long
        app = create_owner_browser_app(root, expected_origin=origin, verify_principal=verifier,
            package=package,
            workspace_bootstrap=workspace_bootstrap, pairing_origin=pairing_origin)
    except AccessUnavailable:
        if workspace_bootstrap is not None:
            raise OwnerServerConfigurationError(
                "workspace bootstrap authority unavailable; inspect local workspace authority "
                "and run host owner initialize-workspace if not initialized") from None
        raise
    except ValueError as exc:
        raise OwnerServerConfigurationError(str(exc)) from exc
    if not (Path(root) / "state/plane/plane.db").exists():
        fresh_owner_setup(root)
        directory = Path(root) / "state/owner"
        if socket_path is None or Path(socket_path) == directory / "owner.sock":
            directory.mkdir(mode=0o700, exist_ok=True)
            _private_directory(directory)
            socket_path = directory / "owner.sock"
        if Path(socket_path).resolve().is_relative_to(Path(root) / "state/plane"):
            raise OwnerServerConfigurationError("pre-activation owner socket must be outside Plane storage")
    socket_path = socket_path or Path(root) / "state/plane/owner.sock"

    class OwnerServer(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            # Let the CLI unwind and remove its owned socket after shutdown.
            # Uvicorn's default re-raises SIGTERM before that outer cleanup.
            if threading.current_thread() is not threading.main_thread():
                raise OwnerServerConfigurationError("owner server must run in the main thread")
            previous = {sig: signal.signal(sig, self.handle_exit)
                        for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                yield
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)

        def handle_exit(self, sig, frame):
            begin_shutdown(app)
            super().handle_exit(sig, frame)

    with private_listener(socket_path) as listener:
        # Trust comes only from the socket's filesystem boundary. In particular,
        # proxy middleware must not turn an attacker-supplied forwarding header
        # into scope.client. The adapter restores only Host; verifier source and
        # identity headers remain unchanged.
        looked, renamed = None, False

        def stop():
            begin_shutdown(app)
            server.should_exit = True

        async def other_name():
            nonlocal looked, renamed
            now = time.monotonic()
            if looked is not None and now - looked < _NAME_LOOK_S:
                return
            looked = now
            try:
                current = own_origin(await verifier.server_status())
            except (AccessDenied, AccessUnavailable):
                return
            if current not in (None, origin):
                renamed = True
                stop()

        config = uvicorn.Config(_serve_authority_app(app, _origin(origin)[1], None if named else other_name),
                                log_level="warning", access_log=False,
                                proxy_headers=False, timeout_graceful_shutdown=5)
        server = OwnerServer(config)
        try:
            with _parent_liveness(parent_liveness_fd, stop):
                server.run(sockets=[listener])
        except SystemExit as exc:
            # Recent uvicorn exits during failed startup; older versions return.
            # Both paths must produce the same actionable local CLI failure.
            if not server.started:
                raise OwnerServerStartupError("owner server startup failed; inspect local server logs") from exc
            raise
        if not server.started:
            raise OwnerServerStartupError("owner server startup failed; inspect local server logs")
        if renamed:
            # Exit 6, as for any address that no longer fits. The service manager starts it again, under the new
            # name; in the foreground a person does.
            raise OwnerServerConfigurationError("this computer's name on Tailscale changed; start the owner server again")
