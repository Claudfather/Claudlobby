"""Finite local preparation using existing authority and foreground serving owners.

No stored workflow, automatic approval, native enrollment or activation, with one
exception: after a Launch whose team card was approved with the messages mark, the
finish may run later on the stored card, with no one present (``_unattended_finish``
in ``host_owner``). The browser retains its explicit plan/launch/receipt protocol;
the terminal stays open.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict
import http.client
import json
import hashlib
import os
from pathlib import Path
import platform
import socket
import signal
import shlex
import subprocess
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from ..command_result import CommandFailure, CommandOutput
from ..paths import waiting_team_file
from ..plane.owner_access import AccessDenied, AccessUnavailable
from ..plane.owner_setup import OwnerSetup

#: The fixed workspace issuer and operational origin of both typed guides.
_WORKSPACE_ORIGINS = ("https://claudfather.ai", "https://plane.claudfather.ai")
#: The native Tailscale the typed Linux guides admit.
LINUX_TAILSCALE = Path("/usr/bin/tailscale")
#: How long a started computer's lasting service has to answer; it is already running.
READY_SECONDS = 15
# An intent-first run only confirms a service that is already up; the page's full sequence covers the rest.
INTENT_FIRST_READY_SECONDS = 3
#: Core's existing line for an owner listener that did not answer.
_NOT_READY = "local owner server did not become ready; inspect serving configuration and private socket"


def _say(terminal, text):
    if terminal is not None:
        terminal.write(text)


def _native_directories(paths):
    from ..supervision_inventory import Adapter, _catalog
    return tuple(_catalog(Adapter(paths.package).catalog())[2])


def _default_install_directory(directories):
    """Offer the folder that keepalive reads only when the native catalog includes it."""
    from .setup import _unit_folder
    directory = _unit_folder()
    return directory if directory in directories else None


def _input(terminal, value, label, default=None, *, optional=False):
    if value is None:
        terminal.write(label + (" [" + json.dumps(str(default), ensure_ascii=True) + "]" if default not in (None, "") else "") + ": ")
        terminal.flush()
        value = terminal.readline(4098)
        if not value or not value.endswith("\n"):
            raise CommandFailure("conflict", "local setup input did not complete")
        value = value.rstrip("\r\n") or default
    if optional and value == "":
        return None
    if value is None or not str(value) or len(str(value)) > 2048 or not str(value).isprintable():
        raise CommandFailure("invalid_argument", "local setup requires explicit printable configuration")
    return str(value)


def _owner_policy_content(before, owner):
    """Replace only the approved YAML entry; preserve unrelated source bytes."""
    import yaml
    text = before.decode("utf-8") if before else ""
    tree = yaml.compose(text)
    def indented(value, indent):
        return "".join(" "*indent+line for line in yaml.safe_dump(value, sort_keys=False, allow_unicode=True).splitlines(True))
    if tree is None:
        return (text + ("\n" if text and not text.endswith("\n") else "")
                + "host:\n  jobs:\n" + indented({"plane-owner": owner}, 4)).encode()
    def pair(node, name):
        return next(((key,value) for key,value in node.value if key.value == name), None)
    def block(node):
        return isinstance(node, yaml.MappingNode) and not node.flow_style
    def last_token(node):
        if isinstance(node, yaml.MappingNode):
            return max((last_token(child) for entry in node.value for child in entry), default=node.end_mark.index)
        if isinstance(node, yaml.SequenceNode):
            return max((last_token(child) for child in node.value), default=node.end_mark.index)
        return node.end_mark.index
    def replace_entry(key, node, value):
        start = key.start_mark.index-key.start_mark.column
        end = last_token(node)
        if end < key.start_mark.index:
            raise CommandFailure("invalid_argument", "aliased owner policy must be made explicit locally")
        if end and text[end-1:end] != "\n":
            newline = text.find("\n",end); end = len(text) if newline < 0 else newline+1
        return (text[:start]+indented(value,key.start_mark.column)+text[end:]).encode()
    host_pair = pair(tree,"host")
    if host_pair is None:
        return (text[:tree.start_mark.index]+"host:\n  jobs:\n"+indented({"plane-owner":owner},4)+text[tree.end_mark.index:]).encode()
    host_key,host = host_pair
    if not block(host):
        if host.value in (None,"",[]) or host.value == "null":
            return replace_entry(host_key,host,{"host":{"jobs":{"plane-owner":owner}}})
        raise CommandFailure("invalid_argument", "managed owner requires a block-style private host policy")
    jobs_pair = pair(host,"jobs")
    if jobs_pair is None:
        at = host.end_mark.index-host.end_mark.column
        return (text[:at]+indented({"jobs":{"plane-owner":owner}},host_key.start_mark.column+2)+text[at:]).encode()
    jobs_key,jobs = jobs_pair
    if not block(jobs):
        if jobs.value in (None,"",[]) or jobs.value == "null":
            return replace_entry(jobs_key,jobs,{"jobs":{"plane-owner":owner}})
        raise CommandFailure("invalid_argument", "managed owner requires block-style host jobs")
    selected = pair(jobs,"plane-owner")
    if selected:
        return replace_entry(*selected,{"plane-owner":owner})
    at = jobs.end_mark.index-jobs.end_mark.column
    return (text[:at]+indented({"plane-owner":owner},jobs_key.start_mark.column+2)+text[at:]).encode()


def _owner_override_plan(root, config):
    """Plan one locally approved private override; never edit the shared default."""
    import yaml
    from ..config import HOST_OVERRIDE_ENV, host_override_path, load_host_jobs
    from ..plane.owner_setup import private_owner_override_parent
    path = host_override_path()
    if (not os.environ.get(HOST_OVERRIDE_ENV) or not path.is_absolute() or path.resolve() != path
            or path == Path.home()/".config/claudlobby/system.yaml"
            or path.is_relative_to(root/"state") or path.parent.stat().st_uid != os.getuid()):
        raise CommandFailure("invalid_argument", "managed connection requires an owned private host override named by "
                             "CLAUDLOBBY_HOST_SYSTEM_YAML, or by a browser-set-up installation's own CLI")
    try:
        private_owner_override_parent(path)
    except AccessDenied as exc:
        raise CommandFailure("invalid_argument", "host override requires a private owned directory and trusted ancestors") from exc
    before, identity = None, None
    if os.path.lexists(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > 1048576):
            raise CommandFailure("conflict", "private host override is redirected or not exclusively owned")
        before = path.read_bytes()
        identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    # Validate all existing policy, preserving every unrelated job and prefix.
    existing = load_host_jobs()["plane-owner"]
    if existing.get("unit") != "service" or existing.get("script") != "$CLAUDLOBBY_CLI":
        raise CommandFailure("conflict", "configured owner execution is not canonical")
    if any(existing.get(key) is not None and existing.get(key) != selected for key, selected in config.items()):
        raise CommandFailure("conflict", "configured owner belongs to different ingress; no policy was replaced")
    document = yaml.safe_load(before) if before else {}
    document = document or {}
    host = document.get("host") or {}; document["host"] = host
    jobs = host.get("jobs") or {}; host["jobs"] = jobs
    owner = dict(jobs.get("plane-owner") or {})
    owner.update(config)
    owner["enroll"] = True
    jobs["plane-owner"] = owner
    content = _owner_policy_content(before, owner)
    try:
        valid = yaml.safe_load(content) == document
    except yaml.YAMLError:
        valid = False
    if not valid:
        raise CommandFailure("conflict", "owner policy cannot preserve unrelated YAML bindings; no file changed")
    return {"binding": {"override": str(path), "sha256": hashlib.sha256(content).hexdigest(), "config": dict(config)},
            "before": before, "identity": identity, "content": content}


def _commit_owner_override(plan):
    """Compare before publishing this consented authoring change, not runtime output."""
    path = Path(plan["binding"]["override"])
    from ..plane.owner_setup import private_owner_override_parent
    private_owner_override_parent(path)
    if plan["before"] is None:
        unchanged = not os.path.lexists(path)
    else:
        info = path.lstat()
        unchanged = (not path.is_symlink() and info.st_nlink == 1
                     and (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns) == plan["identity"]
                     and path.read_bytes() == plan["before"])
    if not unchanged:
        raise CommandFailure("conflict", "private host policy changed after approval; no replacement attempted")
    fd, name = tempfile.mkstemp(prefix=".owner-policy-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(plan["content"]); stream.flush(); os.fchmod(stream.fileno(), 0o600); os.fsync(stream.fileno())
        if plan["before"] is None:
            os.link(temporary, path)  # Create-only, never overwrite an unexpected node.
        else:
            info = path.lstat()
            if ((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns) != plan["identity"]
                    or path.is_symlink() or info.st_nlink != 1 or path.read_bytes() != plan["before"]):
                raise CommandFailure("conflict", "private host policy changed before publication")
            os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _serving_configuration(args, paths, terminal, cli):
    """The owner listener's exact settings, validated by the service's own builder."""
    from ..plane.owner_service import service_command
    config = {
        "origin": _input(terminal, args.origin, "This computer's exact private HTTPS origin"),
        "tailscale": _input(terminal, args.tailscale, "Absolute native Tailscale executable"),
        "workspace_issuer": _input(terminal, args.workspace_issuer, "Exact website issuer"),
        "workspace_origin": _input(terminal, args.workspace_origin, "Exact operational browser origin"),
        "socket": _input(terminal, args.socket, "Private owner socket", str(paths.root / "state/owner/owner.sock")),
        "tailscale_socket": _input(terminal, args.tailscale_socket,
            "Native Tailscale control socket (blank uses its native default)", "", optional=True),
    }
    # The existing service validator validates paths/origins without enrolling it.
    try:
        service_command(paths.root, cli, config)
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "local serving configuration is invalid; review exact HTTPS origins and absolute native paths") from exc
    return config


def _configuration(args, paths, terminal, cli):
    from .setup import _template_config, _local_project, _account_directory, _refuse_unread_unit_folder
    config = _serving_configuration(args, paths, terminal, cli)
    fleet = _input(terminal, args.target_fleet, "First team name", "web-app")
    template = getattr(args, "template", "revenue-web-app")
    project = getattr(args, "project_directory", None)
    repository = args.repository
    if template == "local-project":
        project = _input(terminal, project, "Approved existing local project directory (read/write)")
    else:
        repository = _input(terminal, repository, "Approved existing OWNER/REPO")
    account = getattr(args, "account_directory", None)
    if template == "local-project" and account is None:
        account = os.environ.get("CLAUDE_CONFIG_DIR") or None
    if account is not None:
        account = str(_account_directory(account))
    _template_config(template, fleet, repository, "Validate selected project scope", project_directory=project,
                     **({"account_directory": account} if account is not None else {}))
    directories = _native_directories(paths)
    if not directories:
        raise CommandFailure("unavailable", "native user manager has no installation directory; finish native user setup first")
    default = _default_install_directory(directories)
    if default is None:
        _say(terminal, "Native installation choices: " + json.dumps([str(p) for p in directories]) + "\n")
    directory = Path(_input(terminal, args.install_directory, "Native installation directory", default))
    if directory not in directories:
        raise CommandFailure("invalid_argument", "setup directory is not an observed native search path")
    _refuse_unread_unit_folder(directory)
    if template == "local-project":
        _local_project(project, forbidden=(paths.root, Path(cli).parent.parent, directory))
    _say(terminal, "Local setup configuration (no credentials): " + json.dumps({**config,
        "fleet": fleet, "template": template, "repository": repository, "project_directory": project,
        "account_directory": account, "install_directory": str(directory)}, ensure_ascii=True) + "\n")
    if getattr(args,"provider_signin",None) is not None:
        _say(terminal, "Claude sign-in can be completed in the connected setup after separate local approval. Project/repository access, website login and native Tailscale/Serve access must already be ready.\n")
    else:
        _say(terminal, ("Provider login and local project read/write approval" if template == "local-project" else "Provider/repository login") + ", website login and native Tailscale/Serve access must already be ready.\n"
                       "This guide does not configure those prerequisites.\n")
    _say(terminal, "Managed owner-service enrollment will require explicit local approval and the original browser Launch.\n"
                   if getattr(args, "managed_owner", False) else "Owner serving stays foreground-only; no owner service is enrolled.\n")
    provider=None
    if getattr(args,"provider_signin",None) is not None:
        from ..plane.provider_signin import approved_scope, SigninRefused
        try: provider=approved_scope(args.provider_signin,paths.root,account)
        except (SigninRefused,OSError):
            raise CommandFailure("invalid_argument","Claude sign-in requires the reviewed provider artifact and private account/data paths; existing token setup remains available") from None
    plan = _owner_override_plan(paths.root, config) if getattr(args, "managed_owner", False) else None
    return config, SimpleNamespace(template=template, target_fleet=fleet,
        repository=repository, project_directory=project, account_directory=account, install_directory=directory,
        managed_owner=plan["binding"] if plan else None, managed_owner_plan=plan, provider_signin=provider)


def _ready(path, origin):
    connection = http.client.HTTPConnection("localhost", timeout=0.2)
    try:
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.settimeout(0.2)
        connection.sock.connect(str(path))
        connection.request("GET", "/owner", headers={"Host": urlsplit(origin).netloc})
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


@contextmanager
def _serving(command, path, origin, *, consent=None):
    from ..plane.owner_server import check_listener_available
    # Never take over an unrelated listener; canonical serve owns socket cleanup.
    if path.parent.exists() or path.parent.is_symlink():
        check_listener_available(path)
    with tempfile.TemporaryFile() as log:
        reader = writer = None
        if consent is not None:
            reader, writer = os.pipe()
            command = [*command, "--_parent-liveness-fd", str(reader)]
        # Preserve the canonical operator-facing failure; never forward it into JSON.
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, start_new_session=True,
                **({"pass_fds": (reader,), "stderr": log} if consent is not None else {}))
        except BaseException:
            if writer is not None:
                os.close(writer)
            raise
        finally:
            if reader is not None:
                os.close(reader)
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                if consent is not None:
                    consent.check_cancel()
                if _ready(path, origin):
                    yield process
                    return
                time.sleep(0.05)
            raise CommandFailure("unavailable", "local owner server did not become ready; inspect serving configuration and private socket")
        finally:
            if consent is not None:
                import threading
                from .owner_stdio import _deferred_stops, StdioRefused
                stopped = threading.Event()
                with _deferred_stops(stopped):
                    try:
                        if writer is not None:
                            os.close(writer)
                        if process.poll() is None:
                            process.terminate()
                    finally:
                        while True:
                            try:
                                process.wait()
                                break
                            except KeyboardInterrupt:
                                stopped.set()
                if stopped.is_set():
                    raise StdioRefused("interrupted_unknown")
            else:
                if process.poll() is None:
                    print("Stopping local owner serving; waiting for already-started work to finish. Keep this terminal open.", file=sys.stderr)
                    process.terminate()
                # Preserve terminal behavior; the canonical app drains work.
                while True:
                    try:
                        process.wait()
                        break
                    except KeyboardInterrupt:
                        continue


@contextmanager
def _ssh_waiting():
    """No listener: typed operations arrive on their own admitted SSH channels."""
    class Waiting:
        @staticmethod
        def wait(timeout):
            time.sleep(timeout)
            raise subprocess.TimeoutExpired("owner-ssh-guide", timeout)
    yield Waiting()


def _ssh_origin(source):
    """The server's own logical authority key, bound to the captured destination."""
    import asyncio
    from ..plane.owner_ssh import MAC_TAILSCALE, SSHSessionVerifier
    from ..plane.owner_ingress import NativePrincipalResolver
    from .owner_stdio import StdioRefused
    try:
        verifier = SSHSessionVerifier(source, NativePrincipalResolver(tailscale_binary=MAC_TAILSCALE))
        async def inspect():
            return await asyncio.wait_for(verifier.origin(), 15)
        return asyncio.run(inspect())
    except (AccessDenied, AccessUnavailable, ValueError, OSError, asyncio.TimeoutError):
        raise StdioRefused("ssh_identity_prerequisite_missing") from None


def _require_paired(store):
    """The active owner, or a refusal: a terminal alone cannot start a pairing, only the website's setup does."""
    owner = store.current_grant() if os.path.lexists(store.path) else None
    if owner is None or not owner.active:
        raise CommandFailure("conflict", "this computer is not paired, and pairing now starts from the website's setup; "
                             "open setup on the website and follow its steps. Nothing was changed here")
    return owner


def _operation_retained(root, retained, record):
    from ..plane.owner_setup import _continuation
    return CommandFailure("conflict", "a first-team operation is retained; inspect its original receipt and continue locally",
        data={"request_id":record["request_id"]},
        hint=_continuation(root,retained.grant) if retained and retained.grant else "host update status")


def _launch_handoff(setup, approved, retained):
    if retained.launch_id is None:
        return None
    if retained.grant != approved:
        raise CommandFailure("conflict", "setup approval changed before handoff; inspect the original receipt")
    record = setup.operation(approved)
    if (record is None or record["request_id"] != retained.launch_id
            or record["config_fingerprint"] != retained.launch_plan):
        raise CommandFailure("conflict", "original setup operation changed before handoff")
    return {"state": "launch_handoff", "request_id": retained.launch_id, "config_fingerprint": retained.launch_plan,
            "generation": approved.generation, "source_revision": approved.source_revision}


@contextmanager
def _finish_after_disconnect(paths, store, observed_approval):
    """After serving has drained, a disconnect can still hand off this guide's committed Launch."""
    from .owner_stdio import StdioRefused

    try:
        yield
    except (KeyboardInterrupt, StdioRefused) as exc:
        if isinstance(exc, StdioRefused) and exc.code not in {
            "cancelled", "continued_elsewhere", "disconnected", "interrupted_unknown", "output_unavailable",
        }:
            raise
        approved = observed_approval()
        if approved is not None and approved.messages is not None:
            try:
                setup = OwnerSetup(store)
                handoff = _launch_handoff(setup, approved, setup.retained_state())
                if handoff is not None:
                    start_computer_finish(paths, store, handoff)
            except (Exception, KeyboardInterrupt):
                pass  # Keep the original disconnect if its Launch cannot be proved.
        raise


# A reopen waits this long for its own orphaned guide to let go of the owner socket (_take_over_orphan).
_TAKEOVER_SECONDS = 30


def _same_approval(grant, approval, installation, package):
    """The retained grant is exactly the one this run would approve."""
    return (grant.template, grant.project_directory, grant.account_directory, grant.managed_owner, grant.provider_signin, grant.fleet, grant.repository, grant.installation, grant.source_revision, grant.install_directory) == (
        approval.template, approval.project_directory, approval.account_directory, approval.managed_owner, approval.provider_signin, approval.target_fleet, approval.repository, str(installation.directory), package.source_revision, str(approval.install_directory))


def _take_over_orphan(store, socket, consent, matches):
    """A guarded reopen's own orphan: the guide its page left serving Preview and Launch still holds the socket.

    Only a live guide holding the record (owner_server.guide_record) for the generation of an active, unlaunched
    approval that ``matches`` this run's is asked to stop, the store read again just before; it stops as a cancel does,
    keeping the approval and its generation, and tells its page ``continued_elsewhere``. The reopen waits up to ``_TAKEOVER_SECONDS`` (a cancel still ends it) for
    the record and the socket. Anything else is left alone, and serving refuses as before."""
    from ..plane.owner_server import (OwnerServerConfigurationError, check_listener_available, held_guide,
        request_guide_stop, withdraw_guide_stop)
    def unlaunched():
        retained = OwnerSetup(store).retained_state()
        return (retained if retained.state == "allowed" and retained.grant is not None and retained.launch_id is None
                and retained.launch_plan is None and retained.effective_active and matches(retained.grant) else None)
    held = held_guide(socket)  # almost always None: no store read then
    retained = unlaunched() if held is not None else None
    if retained is None or held[0] != retained.grant.generation or unlaunched() != retained:
        return
    try:
        request_guide_stop(socket, held[1])
    except (OSError, OwnerServerConfigurationError):
        return
    try:
        deadline = time.monotonic() + _TAKEOVER_SECONDS
        while time.monotonic() < deadline:
            consent.check_cancel()
            if held_guide(socket) is None:
                try:
                    check_listener_available(socket)
                    return
                except (OSError, OwnerServerConfigurationError):
                    pass
            time.sleep(0.1)
    finally:
        withdraw_guide_stop(socket)


def _hold_guide_record(stack, socket, generation):
    """The typed browser guide's record while it serves Preview and Launch (_take_over_orphan). Returns the check its
    loop makes between waits: a stop asked for this guide ends it as a cancel does, with ``continued_elsewhere`` so its
    page (an orphan's, or one still open in another window) can say setup went on elsewhere. Best-effort: a guide that
    cannot hold its record runs as before and is never taken over."""
    from ..plane.owner_server import OwnerServerConfigurationError, guide_record, guide_stop_requested
    from .owner_stdio import StdioRefused
    try:
        token = stack.enter_context(guide_record(socket, generation))
    except (OSError, OwnerServerConfigurationError):
        return lambda: None
    def check():
        if guide_stop_requested(socket, token):
            raise StdioRefused("continued_elsewhere")
    return check


@contextmanager
def interrupted():
    """A direct SIGTERM follows the same owned cleanup as terminal cancellation."""
    def stop(_signal, _frame):
        raise KeyboardInterrupt
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# The setup finish for a team card approved with the messages mark: a Launch's (``grant.messages``,
# through ``_SetupCard``) or a team start's (``plane/team_start.py``'s ``StartCard``, whose card always
# carries it). Its effect is fixed by the stored card, whoever starts it: messages on for that one team
# under the card's name (numbered if taken), with answers to its bots' questions when a team start's own
# card said so, and the card's goal sent to that team's lead once.
# Fixed: the goal's request id is derived from the update's, so a second finish finds the first send.
# A team start with no goal (its card's goal is null) sends nothing: its goal reads ``none`` throughout,
# and its lead greets the person itself once they can message each other (setup.py ``TEAM_KICKOFF``).
_GOAL_REQUEST_LABEL = "claudlobby:setup-goal:"
#: The finish record's goal for a card with no goal: nothing to send, now or later.
NO_GOAL = {"state": "none"}


def _unsent(value, reason):
    """The goal of a finish that stopped for ``reason``: not sent, or still none for a card with no goal."""
    return dict(NO_GOAL) if (value or {}).get("goal") == NO_GOAL else {"state": "not_sent", "reason": reason}


def goal_request_id(launch_request_id):
    """The setup goal's message request id, derived from the Launch's request id."""
    from uuid import NAMESPACE_URL, uuid5
    return str(uuid5(NAMESPACE_URL, _GOAL_REQUEST_LABEL + launch_request_id))


def numbered_name(base, taken):
    """The card's name if free, else the first free ``<base>-2`` .. ``<base>-9`` (the base cut to 38
    characters, a trailing hyphen removed, so the numbered name still passes the name rule), else None."""
    if base not in taken:
        return base
    stem = base[:38].rstrip("-")
    return next((f"{stem}-{n}" for n in range(2, 10) if f"{stem}-{n}" not in taken), None)


class _Halt(Exception):
    """A check before the goal's send failed: the goal is not sent, for ``reason``."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _finish_path(root, request_id, suffix):
    return Path(root) / "state" / f"setup-finish-{request_id}.{suffix}"


@contextmanager
def _finish_lock(root, request_id):
    """One finish at a time per Launch: an exclusive flock on a private file in ``state/``, released
    when the holder closes it or dies. On contention, give a status probe one brief chance to release it."""
    from ..plane.owner_setup import _uuid
    import fcntl
    path = _finish_path(root, request_id, "lock")
    if not _uuid(request_id) or path.parent.resolve() != path.parent.absolute():
        raise AccessUnavailable("setup finish lock is unavailable")
    fd = os.open(path,
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise AccessUnavailable("setup finish lock is not a private regular file")
        for attempt in range(2):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 0:
                    time.sleep(0.01)
        else:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _read_goal_request(root, fleet_uid, request_id):
    from ..request_queries import RequestNotFoundError, read_request
    try:
        return read_request(root, fleet_uid, request_id)
    except RequestNotFoundError:
        return None


class _CardEffects:
    """The finish's reach beyond the authority database: names, registration, the lead, receipts, the send."""

    def __init__(self, paths, store, card):
        self.paths, self.store, self.card = paths, store, card

    def _selected(self):
        from ..operation_context import resolve_operation_scope
        selected, origin = resolve_operation_scope(root=self.paths.root, fleet=self.card.fleet,
                                                   package=self.paths.package)
        if origin is not None:
            raise CommandFailure("conflict", "the setup finish requires a local operator")
        return selected

    def taken(self):
        """Every short name already used here: recorded actors (people and bots) and this team's bots."""
        from contextlib import closing
        from ..plane.db import connect_ro, db_file
        from ..plane.identity import aliases_of_kind
        from ..plane.inventory import short_alias
        from ..plane.schema_state import require_current_schema
        with closing(connect_ro(db_file(self.paths.root))) as conn:
            conn.execute("BEGIN")
            require_current_schema(conn)
            names = {short_alias(alias) for alias in aliases_of_kind(conn, "actor")}
        return names | set(self._selected().fleet.bots)

    def register(self, alias, check):
        """Register the card's name (the card was the consent) and read the ids the finish binds.
        ``check()`` runs inside the registration's admission, just before the name is written."""
        from .host_owner import _grant_preview, _register_actor
        from ..runtime_admission import RuntimeIdentity, mutation_admission
        with mutation_admission(self.paths.root, identity=RuntimeIdentity.current()) as release:
            preview = _grant_preview(self.paths, self.store, self.card.fleet, alias, release)
        if preview["actor_uid"] is None:
            preview = _register_actor(self.paths, self.store, self.card.fleet, alias, preview, check)
        lead = self._selected().fleet.manager
        return {"owner": preview["owner"], "fleet_uid": preview["bindings"]["fleet_uid"],
                "actor_uid": preview["actor_uid"], "lead_uid": preview["bindings"]["bots"].get(lead)}

    def receipt(self, fleet_uid, request_id):
        """The retained request under ``request_id``, or None when none exists."""
        return _read_goal_request(self.paths.root, fleet_uid, request_id)

    def send(self, alias, request_id, text, check):
        from .message_write import send_to_lead
        send_to_lead(self.paths.root, package=self.paths.package, fleet=self.card.fleet, alias=alias,
                     request_id=request_id, text=text, check=check)


def _preview_payload(conn, grant):
    row = conn.execute("SELECT payload FROM setup_previews WHERE generation=?", (grant.generation,)).fetchone()
    if row is None:
        raise AccessUnavailable("the launched Preview is not recorded")
    return json.loads(row["payload"])


class _SetupCard:
    """A Launch's team card as the finish reads it: the retained approval, and its Preview row, where the
    finish keeps its record (``messages``) and who finishes (``finish``) beside the launched ``goal``.
    ``plane/team_start.py``'s ``StartCard`` answers the same for a team start."""

    #: This card never says that the person may answer the bots' questions.
    answers = False

    def __init__(self, store, grant):
        self.store, self.grant, self.fleet = store, grant, grant.fleet

    @property
    def alias(self):
        return self.grant.messages["alias"]

    @staticmethod
    def schema(conn):
        OwnerSetup._schema(conn)

    def payload(self, conn):
        OwnerSetup._schema(conn)
        return _preview_payload(conn, self.grant)

    def save(self, conn, payload):
        conn.execute("UPDATE setup_previews SET payload=? WHERE generation=?",
                     (json.dumps(payload), self.grant.generation))

    def stands(self, conn):
        OwnerSetup._schema(conn)
        return _approval_stands(self.store, conn, self.grant)

    def check_frozen(self, record, text):
        OwnerSetup(self.store).check_frozen(self.grant, record, text)


def _card(store, grant):
    """The finish's card: a Launch's approval wrapped, or a card as it is."""
    from ..plane.owner_setup import SetupGrant
    return _SetupCard(store, grant) if isinstance(grant, SetupGrant) else grant


def _keep(store, card, value, *, key="messages"):
    """Write the finish's record (or, as ``finish``, who will finish) into the card's row, in its own
    transaction. ``card`` may be a Launch's approval."""
    card = _card(store, card)
    with store._connection(write=True) as conn:
        card.save(conn, {**card.payload(conn), key: value})
    return value


_REASONS = {"revoked": "setup_withdrawn", "stale": "stale_binding"}


def _approval_stands(store, conn, grant):
    """Read-only: None while this approval stands for an active owner; else ``revoked`` or ``stale``."""
    from ..plane.owner_setup import setup_still_stands
    row = conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
    if row is None or OwnerSetup._grant(row) != grant:
        return "stale"
    standing = setup_still_stands(store, conn, row["active"], grant)
    if standing is not None:
        return "revoked" if standing == "revoked" else "stale"
    owner = store._grant(conn)
    return "stale" if owner is None or not owner.active else None


def _still_stands(store, card):
    """A check that raises ``_Halt`` unless the card's approval still stands (read-only)."""
    def check():
        with store._connection() as conn:
            reason = card.stands(conn)
        if reason is not None:
            raise _Halt(reason)
    return check


def _stands(store, conn, card, value):
    """None while the approval stands, the owner is the one the finish bound, and (once granted) the
    grant row holds the recorded actor and name; else the reason: ``revoked`` or ``stale``."""
    reason = card.stands(conn)
    if reason is not None:
        return reason
    if store._grant(conn).revision != value["owner_revision"]:
        return "stale"
    if value.get("state") == "allowed" and not _grant_holds(store, conn, value):
        return "revoked"
    return None


def _grant_holds(store, conn, value):
    """The message grant the finish wrote still exists, for the current owner, with its actor and name."""
    owner = store._grant(conn)
    if owner is None or not owner.active or owner.revision != value["owner_revision"]:
        return False
    return _theirs(conn, "message_grants", value) is True


def _theirs(conn, table, value):
    """Whether the team's permission in ``table`` stands under the record's actor and name; None when none stands."""
    from ..plane.provider_signin import _names
    held = (conn.execute(f"SELECT actor_uid, actor_alias FROM {table} WHERE owner_revision=? AND fleet_uid=?",
                         (value["owner_revision"], value["fleet_uid"])).fetchone() if table in _names(conn) else None)
    return None if held is None else (held["actor_uid"], held["actor_alias"]) == (value["actor_uid"], value["alias"])


def _admit(store, card, ids, value, *, early=False):
    """Re-check and write in one immediate transaction: the grants and the record, or none of them.

    Messages, and with them answers to the bots' questions when this start's own card said so (``card.answers``):
    both or neither. One that stands under another name stays as it is, and the other isn't given beside it.

    ``early`` (the early pass of a team start's finish) writes only when it allows. Any other outcome it answers and
    leaves off the record, so the finish itself decides it when the team's update is done."""
    value = {**value, "fleet_uid": ids["fleet_uid"], "actor_uid": ids["actor_uid"],
             "lead_uid": ids["lead_uid"], "owner_revision": ids["owner"].revision}
    with store._connection(write=True) as conn:
        payload = card.payload(conn)
        reason = _stands(store, conn, card, value)
        if reason is None and store._grant(conn) != ids["owner"]:
            reason = "stale"
        messages = _theirs(conn, "message_grants", value)
        answers = _theirs(conn, "answer_grants", value) if card.answers else None
        if reason is not None:
            value.update(state=reason, reason=_REASONS[reason], goal=_unsent(value, reason))
        elif messages is False or messages is None and answers is False:
            # Approved at the terminal under another name: left as it is.
            value.update(state="kept", goal=_unsent(value, "other_grant"))
        else:
            for action in ("message", *(["answer"] if card.answers and answers is not False else [])):
                store._allow_action_in(conn, action, ids["owner"], value["fleet_uid"], value["actor_uid"], value["alias"])
            value.update(state="allowed", goal=dict(NO_GOAL) if value["goal"] == NO_GOAL
                         else {"request_id": value["goal"]["request_id"], "state": "pending"}
                         if value["lead_uid"] is not None else {"state": "not_sent", "reason": "no_lead"})
        if not early or value["state"] == "allowed":
            card.save(conn, {**payload, "messages": value})
    return value


def _sent(view, value, text):
    """``sent`` reports sender submission for a matching receipt; receiver evidence is separate."""
    from ..message_payload import MessageBody
    from ..request_receipts import semantic_digest
    expected = semantic_digest({"body": MessageBody.from_input(text).text.encode("utf-8"), "kind": "chat"})
    if (view.operation != "message.send" or view.caller_uid != value["actor_uid"]
            or view.recipient_uid != value["lead_uid"] or view.semantic_sha256 != expected
            or (value.get("by") == "computer" and view.provenance != {"carrier": "setup_finish"})):
        return {"state": "unknown", "reason": "request_id_taken"}
    if any(item.transport is not None and item.transport.status == "submitted" for item in view.transmissions):
        return {"state": "sent"}
    return {"state": "unknown", "reason": "send_uncertain"}


def _goal(paths, store, card, record, value, effects):
    """Send the card's goal once: look its id up first (never resend), then check and send.

    ``record`` is the update the finish runs under. A team start's may be a later one than its own
    (``_finish_team``): its goal is then the one its row keeps, and the team file is not read again."""
    start = getattr(card, "request_id", None)  # a team start's id; None for a guide's Launch
    late = start is not None and start != record["request_id"]
    goal = value["goal"]
    request_id = goal["request_id"]
    with store._connection() as conn:
        text = card.payload(conn)["goal"]
    try:
        view = effects.receipt(value["fleet_uid"], request_id)
    except Exception:
        return {**goal, "reason": "receipt_unavailable"}
    if view is not None:
        return {"request_id": request_id, **_sent(view, value, text)}
    if goal["state"] == "unknown":
        # A missing receipt cannot undo an earlier, possibly submitted send.
        return goal

    def check(ctx, route):
        """Immediately before the send, inside runtime admission."""
        from ..git_update import healthy_done, read_update, settled_update
        from ..plane.owner_setup import managed_setup
        # The update the finish began under is still the computer's current one: none came since.
        package = managed_setup(paths.root)
        current = read_update(package.installation)
        if (current != record or not (settled_update(current) if late else healthy_done(current))
                or package.source_revision != record["target"]):
            # A team start's finish can run again under the next update, so its goal keeps waiting.
            raise _Halt("stale" if start is None else "update_changed")
        if (ctx.caller.uid, ctx.caller.alias) != (value["actor_uid"], value["alias"]):
            raise _Halt("stale")
        if route.peer.uid != value["lead_uid"]:
            # An update gave the team another lead: the next finish reads it (``_lead_now``).
            raise _Halt("stale" if start is None else "update_changed")
        with store._connection() as conn:
            reason = _stands(store, conn, card, value)
            if reason is not None:
                raise _Halt(reason)
            if card.payload(conn)["goal"] != text:
                raise _Halt("goal_changed")
        if late:
            return
        try:
            card.check_frozen(record, text)
        except (AccessDenied, AccessUnavailable, OSError, ValueError, KeyError):
            raise _Halt("goal_changed") from None

    try:
        effects.send(value["alias"], request_id, text, check)
    except _Halt as halt:
        return {"request_id": request_id, "state": "pending" if halt.reason == "update_changed" else "not_sent",
                "reason": halt.reason}
    except Exception:
        pass  # An error can follow an effect: only the receipt says what happened.
    try:
        view = effects.receipt(value["fleet_uid"], request_id)
    except Exception:
        return {"request_id": request_id, "state": "unknown", "reason": "receipt_unavailable"}
    if view is None:
        return {"request_id": request_id, "state": "pending", "reason": "send_unavailable"}
    return {"request_id": request_id, **_sent(view, value, text)}


def _lead_now(store, card, value, effects):
    """A team start's record whose goal still waits, with the team's lead as it is now: an update may have
    changed it since the record was written. A goal that has a receipt went to the lead recorded, and
    keeps it; what cannot be read changes nothing, and the send's own check then refuses."""
    try:
        if effects.receipt(value["fleet_uid"], value["goal"]["request_id"]) is not None:
            return value
        lead = effects.register(value["alias"], _still_stands(store, card))["lead_uid"]
    except Exception:
        return value
    return value if lead in (None, value["lead_uid"]) else _keep(store, card, {**value, "lead_uid": lead})


def card_answer(store, grant, value):
    """The finish's answer from its record; ``allowed`` only while the grant row still holds. ``grant``
    is the card, or a Launch's approval."""
    answer = {key: value[key] for key in ("state", "reason", "by", "alias", "renamed") if key in value}
    if "goal" in value:
        answer["goal"] = {key: value["goal"][key] for key in ("state", "reason") if key in value["goal"]}
    if value.get("state") == "allowed":
        with store._connection() as conn:
            _card(store, grant).schema(conn)
            if not _grant_holds(store, conn, value):
                answer.update(state="revoked", reason="messages_revoked")
    return answer


def _unsettled(value):
    """A record a later finish carries on: in progress, or allowed with its goal still ``pending`` (a
    finish that ended between the checked transaction and the goal's record)."""
    return value.get("state") == "in_progress" or (
        value.get("state") == "allowed" and (value.get("goal") or {}).get("state") == "pending")


def _pending_goal_status(root, launch_id, value, text):
    """A cut-off finish may have committed a request before recording its outcome."""
    goal = value["goal"]
    try:
        if goal["request_id"] != goal_request_id(launch_id):
            return {"state": "unknown", "reason": "request_id_taken"}
        view = _read_goal_request(root, value["fleet_uid"], goal["request_id"])
        return goal if view is None else _sent(view, value, text)
    except Exception:
        return {"state": "unknown", "reason": "receipt_unavailable"}


#: The page finishes because the computer's own finish failed (``computer_finish_failed``), or, read by
#: ``card_status``, because it no longer runs and nothing settled.
COMPUTER_FAILED = {"starter": "page", "reason": "computer_failed"}


def card_status(store, retained):
    """For the status run and ``setup-status``: the marked approval's finish answer and launched goal.

    ``finish`` is the stored record, except: ``{"starter": "computer"}`` while no finish settled reads as
    ``COMPUTER_FAILED`` once nothing holds the computer finish's liveness lock, and with ``"running": true``
    while it holds it and no finish has begun; ``running`` is added while a finish record is unsettled."""
    grant = retained.grant if retained is not None else None
    if grant is None or grant.messages is None:
        return None
    # Probed before the record is read: a finish that settles its record and exits in between then
    # reads as settled, never as one that failed.
    held = finish_running(store.root, retained.launch_id, "alive")
    with store._connection() as conn:
        OwnerSetup._schema(conn)
        row = conn.execute("SELECT payload FROM setup_previews WHERE generation=?", (grant.generation,)).fetchone()
        payload = json.loads(row["payload"]) if row is not None else {}
    value = payload.get("messages")
    finish = payload.get("finish")
    # The computer's own finish holds its liveness lock from the waiter's start to its exit
    # (``_start_waiter``): while no finish has settled, one that no longer holds it has failed,
    # however it ended (a waiter that gave up, a deadline, a signal or a kill).
    computer = finish == {"starter": "computer"} and (value is None or _unsettled(value))
    alive = computer and held
    running = None
    if value is not None and _unsettled(value):
        running = alive or finish_running(store.root, retained.launch_id)
        if not running and value["state"] == "allowed":
            value = {**value, "goal": _pending_goal_status(store.root, retained.launch_id, value, payload.get("goal"))}
    if computer and not alive and (value is None or _unsettled(value)):
        finish = dict(COMPUTER_FAILED)
    if value is not None and _unsettled(value):
        finish = {**(finish or {}), "running": running}
    elif value is None and computer and alive:
        finish = {**finish, "running": True}
    return {"messages": card_answer(store, grant, value) if value is not None else None, "goal": payload.get("goal"),
            "finish": finish}


def card_line(answer):
    """One key=value line for a terminal: never the goal text."""
    if answer is None:
        return "setup_messages state=none"
    goal = answer.get("goal") or {}
    fields = (("state", answer.get("state")), ("reason", answer.get("reason")), ("by", answer.get("by")),
              ("alias", answer.get("alias")), ("goal", goal.get("state")), ("goal_reason", goal.get("reason")))
    return "setup_messages " + " ".join(f"{key}={value}" for key, value in fields if value is not None)


# Who finishes a marked Launch (04b2). The service managers whose computers start the finish by
# themselves: the one place that names a platform. Keyed as ``update_job`` keys its manager. A Mac
# joins later through this same check, the same waiter argument and the same record (D23).
COMPUTER_FINISH_MANAGERS = frozenset({"Linux"})
#: A starter's environment never carries these: no bot or fleet selector, no sealed release.
_STARTER_REFUSED = ("CLAUDLOBBY_RELEASE_ID", "CLAUDLOBBY_ARTIFACT_ID")


#: The computer's own finish (the unattended ``--_finish-setup``) ends by itself this many seconds after
#: it starts. What it waits for is bounded, and the longest is the goal's send (``deliver_bound_message``):
#: the box read (5 s), the recipient's compaction (60 s), a box that holds text (5 s), the native send
#: (30 s, then up to 3 s to stop it), the receipt wait (10 s) and at most two Enter repairs (15 s press,
#: 12 s recheck each): about 165 s, plus 5 s for each busy Plane connection on the way. Its one operator gate, in
#: ``_unattended_finish``, comes first and takes up to ``supervision_inventory.SETTLE_S`` (120 s: the
#: Launch's services and timers may still be loading when the waiter sees the update DONE) plus one read;
#: nothing later in the finish reads the gate again. Together about 290 s, added up from these limits and
#: not timed, which leaves about 70 s for everything else.
#: The early pass of a team start's finish is a process of its own, with this deadline and a gate of its own
#: that settles sooner (``EARLY_GATE_SETTLE_S``). It sends nothing, and the waiter ends it before the finish.
#: The page's and a terminal's finish have no deadline.
UNATTENDED_FINISH_DEADLINE_S = 360
_DEADLINE_EXIT = 124
#: The settle time of the operator gate for the early pass of a team start's finish (``--_finish-early``), in place
#: of the gate's 120 s. That pass runs while the team's other bots still come up, so the unit catalog may move
#: under its gate, and it is only of use until they are up: the waiter ends it then, and the finish itself follows
#: with the gate's full time. Chosen to allow the gate's first few reads again (after 1, 2, 4 and 8 s), not timed.
EARLY_GATE_SETTLE_S = 15


@contextmanager
def unattended_deadline():
    """Arm the unattended finish's deadline for the block. A daemon timer, not a signal: it fires whatever
    the main thread is blocked in. At the deadline the process exits (``os._exit``) and releases its
    lock. A native transport child already in its own session may still complete the original paste.

    No second send: a strict owner send commits the request derived from the Launch before any native
    effect. Status reads that receipt when the Finish stopped with a pending goal, and a later Finish
    never sends when one exists. An unsettled attempt may have reached the lead."""
    timer = threading.Timer(UNATTENDED_FINISH_DEADLINE_S, _deadline_reached)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _deadline_reached():
    """One key=value line to the finish's log, then out."""
    try:
        os.write(2, b"setup_finish state=deadline\n")
    except OSError:
        pass
    os._exit(_DEADLINE_EXIT)


def computer_can_finish(root):
    """Whether this computer's own starter can finish a marked Launch: its service manager is one in
    ``COMPUTER_FINISH_MANAGERS``, the guide is not on the managed Mac runtime, and the stable launcher
    is the one ``setup_handoff_argv`` accepts. The Preview's ``finish`` and the guide's start both ask
    this, and only this. Reads only; anything it cannot tell is False."""
    try:
        if platform.system() not in COMPUTER_FINISH_MANAGERS:
            return False
        from ..standalone import installation as module
        from ..plane.owner_setup import managed_setup
        installation = managed_setup(Path(root)).installation
        if module.managed_browser_runtime(installation) is not None:
            return False
        _host, body = module._entry_python(installation)
        return body == Path(module.__file__).read_bytes()
    except Exception:
        return False


def _finish_log(root, request_id):
    """``state/setup-finish-<launch request id>.log``, beside the finish's lock; never under ``runtime/``."""
    from ..plane.owner_setup import _uuid
    if not _uuid(request_id):
        raise AccessUnavailable("setup finish log is unavailable")
    return _finish_path(root, request_id, "log")


def finish_log_status(root, request_id):
    """For ``setup-status`` only: the log's path and whether it exists. Nothing reads the log, and the
    status run sent to a page never carries the path."""
    try:
        path = _finish_log(root, request_id)
    except AccessUnavailable:
        return None
    return {"path": str(path), "exists": os.path.lexists(path)}


def _open_finish_log(root, request_id):
    """Create the log once, private, in a private ``state/``; refuse an existing file or a symlink."""
    path = _finish_log(root, request_id)
    state = path.parent
    info = state.lstat()
    if (state.resolve() != state.absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise AccessUnavailable("setup finish log directory is not private")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _start_waiter(paths, data):
    """Start the terminal's setup waiter for this Launch, detached, once. True when started.

    The waiter (``setup_handoff_argv``) watches the update record and, when the Launch is healthy and
    DONE, runs ``host owner setup --_finish-setup`` with no terminal (``_unattended_finish``). Its own
    session; working directory ``/``; umask 077; stdin ``/dev/null``; stdout and stderr the log; no
    other descriptor, so it holds neither the page's SSH channel open nor a runtime reader lease
    against the cutover. The guide's fixed profile environment, as it is. Any failure is False.

    For a team start it may run one pass before that, as a child: once the record says that the team's
    lead is up (``lead_ready``), the same command with ``--_finish-early``, which only allows the person's
    messages. The waiter ends that child before it runs the finish, and on every other way out.

    One more descriptor, on purpose: the Launch's liveness lock (``state/setup-finish-<id>.alive``),
    taken here before the start and handed over, so the waiter, then the finish it execs, holds it until
    that process exits however it ends; ``card_status`` reads its release as the computer's finish
    failing. The early pass gets neither this lock nor the log. Already held (another waiter for this
    Launch alive) is False."""
    fd = alive = None
    try:
        from ..standalone.installation import setup_handoff_argv
        from .host_owner import _GENERATED
        environment = dict(os.environ)
        if any(key in environment for key in (*_GENERATED, *_STARTER_REFUSED)):
            return False
        bound = {key: data[key] for key in ("state", "generation", "request_id", "config_fingerprint",
                                            "source_revision")}
        argv = setup_handoff_argv(paths.package.installation, bound)
        alive = _take_alive(paths.root, data["request_id"])
        if alive is None:
            return False
        fd = _open_finish_log(paths.root, data["request_id"])
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, cwd="/", env=environment,
                         start_new_session=True, close_fds=True, pass_fds=(alive,), umask=0o077)
        return True
    except Exception:
        return False
    finally:
        for held in (fd, alive):
            if held is not None:
                os.close(held)


def _take_alive(root, request_id):
    """The Launch's liveness lock, exclusive and non-blocking with one brief retry: its descriptor, or
    None when another process holds it. Private regular file in ``state/``, as the finish's own lock."""
    from ..plane.owner_setup import _uuid
    import fcntl
    path = _finish_path(root, request_id, "alive")
    if not _uuid(request_id) or path.parent.resolve() != path.parent.absolute():
        raise AccessUnavailable("setup finish liveness is unavailable")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise AccessUnavailable("setup finish liveness is not a private regular file")
        for attempt in range(2):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if attempt == 0:
                    time.sleep(0.01)  # a status probe's brief shared hold, as ``_finish_lock``
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def start_computer_finish(paths, store, data):
    """After the guide's ``launch_handoff``: for a stored approval with the messages mark, start the
    computer's own finish (``_start_waiter``) once, and record who will finish as ``payload["finish"]``.

    The mark is read from the stored approval, never from a frame. The record is ``{"starter":
    "computer"}``; ``{"starter": "page", "reason": "not_supported"}`` where ``computer_can_finish`` is
    false; ``{"starter": "page", "reason": "waiter_unavailable"}`` when the start failed; later
    ``computer_finish_failed`` may replace ``computer`` with ``{"starter": "page", "reason":
    "computer_failed"}``. It is a display hint: nothing decides from it. Never raises and never waits; the Launch result is the caller's,
    unchanged. Returns the record, or None for anything else (an unmarked approval starts and records
    nothing).

    Every exception stops here, ``KeyboardInterrupt`` too: ``interrupted`` turns SIGTERM and SIGHUP into
    one, and a signal during the start or the record must not turn a good Launch into an error frame.
    A start that did not complete records ``waiter_unavailable``, even if a waiter was already started:
    the page then finishes as well, and the finish's lock and once-only record keep that to one finish."""
    try:
        if not isinstance(data, dict) or data.get("state") != "launch_handoff":
            return None
        retained = OwnerSetup(store).retained_state()
        grant = retained.grant
        if (grant is None or grant.messages is None or retained.launch_id != data.get("request_id")
                or grant.generation != data.get("generation")):
            return None
    except BaseException:
        return None
    return start_finish(paths, store, _SetupCard(store, grant), data)


def start_finish(paths, store, card, data):
    """Start the computer's own finish for ``card`` (``_start_waiter``) once, and record who will finish
    as the card row's ``finish``: ``start_computer_finish``'s records, for a Launch or a team start
    (``data`` names its update as the waiter binds it, the team start's plan id as the generation).
    Never raises and never waits; returns the record."""
    value = {"starter": "page", "reason": "waiter_unavailable"}  # Until the start completes.
    try:
        if not computer_can_finish(paths.root):
            value = {"starter": "page", "reason": "not_supported"}
        elif _start_waiter(paths, data):
            value = {"starter": "computer"}
    except BaseException:
        pass
    try:
        _keep(store, card, value, key="finish")
    except BaseException:
        pass  # The status then shows no ``finish``; the page reads that as its own finish.
    return value


def computer_finish_failed(store, binding):
    """The computer's own finish (``_unattended_finish``) ended with an error or an interrupt: record that the page
    finishes, as ``payload["finish"] = {"starter": "page", "reason": "computer_failed"}``.

    Only over this Launch's or team start's own ``{"starter": "computer"}`` (the binding the waiter carried
    names the retained marked approval's generation and Launch, or a team start's plan and update), and
    only while no finish has settled a record (none yet, or one a later finish carries on). A display hint
    like the others: it grants, sends and decides nothing, and the page's finish takes the same lock and
    once-only record. Never raises."""
    try:
        from ..standalone.installation import _setup_binding
        from ..plane.team_start import named_start
        generation, request_id = _setup_binding(binding)[:2]
        card = named_start(store, binding)
        with store._connection(write=True) as conn:
            if card is None:
                OwnerSetup._schema(conn)
                retained = OwnerSetup(store)._retained_state(conn)
                grant = retained.grant
                if (grant is None or grant.messages is None or grant.generation != generation
                        or retained.launch_id != request_id):
                    return None
                card = _SetupCard(store, grant)
            payload = card.payload(conn)
            value = payload.get("messages")
            if payload.get("finish") != {"starter": "computer"} or value is not None and not _unsettled(value):
                return None
            failed = dict(COMPUTER_FAILED)
            card.save(conn, {**payload, "finish": failed})
        return failed
    except Exception:
        return None


def finish_running(root, request_id, suffix="lock"):
    """Whether a process holds this Launch's finish lock (``alive``: its liveness lock) now: a
    non-creating open and a shared, non-blocking probe, released at once. A missing file, or one this
    open refuses, is not held: a holder opens the same file the same way, so it cannot hold one this
    open refuses."""
    import fcntl
    from ..plane.owner_setup import _uuid
    if not _uuid(request_id):
        return False
    try:
        fd = os.open(_finish_path(root, request_id, suffix),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def _card_messages(paths, store, grant, record, *, by, effects=None):
    """The finish for a marked card, after a healthy Launch or team start (``grant``: the Launch's
    approval, or the team start's ``StartCard``): lock, record, label, registration, one checked
    transaction, then the goal's checked send and receipt match. Safe to run again.

    ``record`` is the update the finish runs under. The lock and the goal's message id come from the
    team start's own id, never from a later update's: two finishes under two updates are one finish."""
    return _card_pass(paths, store, grant, record, by=by, effects=effects)


def _card_pass(paths, store, grant, record, *, by, effects=None, early=False):
    """One pass of the finish for a marked card, under its lock: ``_card_messages`` is the whole of it.

    ``early`` is the early pass of a team start (``_team_finished``), which only allows: the label, the
    registration and the one checked transaction that writes the permission (``_admit``), and then it
    ends. Where it does not allow (the name is taken, the approval no longer stands, a permission stands
    under another name), it answers so and records no outcome: it leaves at most the label and the
    registered name, as a finish that was cut off does, and the finish itself decides. A record that
    another pass has settled, allowed or refused, it leaves exactly as it is. It never looks at the
    team's lead again and never comes to the goal, so it sends nothing and writes nothing about the goal
    beyond what the permission's own record holds. The finish itself follows it and carries on from that
    record, as after any finish that was cut off."""
    card = _card(store, grant)
    effects = effects or _CardEffects(paths, store, card)
    request_id = getattr(card, "request_id", record["request_id"])

    def refused(value):
        # An outcome that does not allow is the finish's to record, never the early pass's.
        return value if early else _keep(store, card, value)
    with _finish_lock(paths.root, request_id) as held:
        if not held:
            return {"state": "in_progress", "by": by}
        with store._connection() as conn:
            payload = card.payload(conn)
        value, goal = payload.get("messages"), NO_GOAL if payload.get("goal") is None else None
        if value is None or value.get("state") == "in_progress":
            if value is not None and value.get("by") != by:
                value = {**value, "finished_by": by}  # another finisher's record, carried on: who finished it
            stands = _still_stands(store, card)
            try:
                # Before any name is read, and again inside the registration's admission just before
                # the name is written: a withdrawn or re-paired approval registers nothing.
                stands()
                if value is None:
                    base = card.alias.removeprefix("human:")
                    name = numbered_name(base, effects.taken())
                    if name is None:
                        return card_answer(store, card, refused({
                            "state": "name_taken", "by": by, "alias": card.alias, "renamed": False,
                            "goal": dict(goal) if goal else _unsent(None, "name_taken")}))
                    # Written before anything is registered: a finish that dies resumes with this label.
                    value = _keep(store, card, {"state": "in_progress", "by": by, "alias": "human:" + name,
                        "renamed": name != base,
                        "goal": dict(goal) if goal else {"request_id": goal_request_id(request_id)}})
                ids = effects.register(value["alias"], stands)
            except _Halt as halt:
                start = value or {"by": by, "alias": card.alias, "renamed": False}
                return card_answer(store, card, refused({**start, "state": halt.reason,
                    "reason": _REASONS[halt.reason],
                    "goal": dict(goal) if goal else _unsent(None, halt.reason)}))
            value = _admit(store, card, ids, value, early=early)
        elif not early and hasattr(card, "request_id") and _unsettled(value):
            value = _lead_now(store, card, value, effects)
        if not early and value["state"] == "allowed" and value["goal"]["state"] in ("pending", "unknown"):
            value = _keep(store, card, {**value, "goal": _goal(paths, store, card, record, value, effects)})
        return card_answer(store, card, value)


def _completed(args, paths, store, terminal, retained, record, package, *, consent=None, unattended=False):
    """``unattended``: started with no terminal (``_unattended_finish``). Only a card-approved Launch may
    finish so here (a team start finishes in ``_team_finished``); anything else is refused here, before
    any output or write."""
    from ..plane.owner_setup import OwnerSetup
    from ..git_update import healthy_done
    from ..standalone.installation import _setup_binding
    from .host_owner import _setup_messages
    grant = retained.grant
    if unattended and (consent is not None or terminal is not None or grant is None or grant.messages is None):
        raise CommandFailure("conflict", "owner changes require an interactive operator terminal")
    actual = (grant.generation,record["request_id"], record["config_fingerprint"], record["target"])
    expected = getattr(args, "finish_setup", None)
    if (consent is not None and expected is None
            or expected is not None and _setup_binding(expected) != actual
            or not healthy_done(record)
            or package.source_revision != record["target"] or OwnerSetup(store).operation(grant) != record
            or getattr(args, "target_fleet", None) not in (None, grant.fleet)):
        raise CommandFailure("conflict", "the original setup is not current healthy DONE; inspect its original receipt")
    if grant.messages is not None:
        # The team card carried the messages mark: its finish, never the three optional cards.
        by = "computer" if unattended else "page" if consent is not None else "terminal"
        messages = _card_messages(paths, store, grant, record, by=by)
        # Unattended, the line goes to the finish's log: never the name (nor, as ever, the goal).
        shown = {key: value for key, value in messages.items() if key != "alias"} if unattended else messages
        return CommandOutput({"state": "setup_complete", "request_id": record["request_id"], "messages": messages},
                             lines=(card_line(shown),))
    _say(terminal, "Your original team setup completed. Configuration and serving are not repeated. Provider/setup approval did not grant messages.\n")
    messages = _setup_messages(paths, store, terminal, grant.fleet,
        **({"consent": consent} if consent is not None else {}))
    return CommandOutput({"state": "setup_complete", "request_id": record["request_id"], "messages": messages},
        lines=("Original setup finished; no Launch or message was sent again.",))


def _team_finished(binding, paths, store, card, record, package, *, by, early=False):
    """The finish of a team start (``plane/team_start.py``'s ``StartCard``, whose card always carries the
    messages mark), by the binding the finish was started with: that start's plan and update, its
    addition healthy DONE at the installed revision, carrying exactly the card's team file. It applies
    only what the card showed (``_card_messages``), and an unattended one is refused anything else.

    ``early`` is the early pass, which the computer's own waiter starts while the addition still brings
    the team's other bots up. In the place of healthy DONE it takes the record's own proof that this
    update has brought the team's lead up (``git_update.lead_proven``), never the record's ``lead_ready``,
    which is only the waiter's cue. Every other check is the same, and it only allows (``_card_pass``).
    A refusal here writes nothing."""
    from ..git_update import healthy_done, lead_proven
    from ..standalone.installation import _setup_binding
    scope = record.get("addition_scope")
    if (_setup_binding(binding) != (card.plan_id, record["request_id"], record["config_fingerprint"],
                                              record["target"])
            or not (healthy_done(record)
                    or early and lead_proven(record, card.fleet, _lead_of(paths, package, card, record)))
            or package.source_revision != record["target"]
            or scope != {"manifests": {card.start["path"]: card.start["sha256"]}}):
        raise CommandFailure("conflict", "the team's lead is not up by this start's own update, or the update is "
                                         "another one; nothing was allowed"
                             if early else "the team start is not current healthy DONE; inspect its update")
    return _start_finished(paths, store, card, record, by=by, **({"early": True} if early else {}))


def _lead_of(paths, package, card, record):
    """The bot that leads the card's team, for the early pass: by the committed configuration, which has to be the
    one that ``record`` published, with the team from the card's own team file. None when that can't be said, and
    then no lead counts as up."""
    from ..active_config import read_current_config
    from ..config_plan import PlanError
    try:
        current = read_current_config(paths.root, installation=package.installation, revision=record["target"])
        if current != record.get("candidate_config") or current["fleets"][card.fleet]["manifest"] != card.start["path"]:
            return None
        return current["identities"]["fleets"][card.fleet]["manager"]
    except (PlanError, OSError, ValueError, KeyError, TypeError):
        return None


def _start_finished(paths, store, card, record, *, by, early=False):
    """The finish itself, once its caller checked ``record``, and its answer. ``early``: the pass that only
    allows (``_card_pass``), whose answer says so: the start is not finished by it."""
    messages = (_card_pass(paths, store, card, record, by=by, early=True) if early
                else _card_messages(paths, store, card, record, by=by))
    # Unattended, the line goes to the finish's log: never the name (nor, as ever, the goal).
    shown = {key: value for key, value in messages.items() if key != "alias"} if by == "computer" else messages
    return CommandOutput({"state": "early_pass" if early else "setup_complete", "request_id": card.request_id,
                          "messages": messages}, lines=(card_line(shown),))


def run(args, paths, store, terminal, *, consent=None, profile=None, ssh=None, unattended=False, early=False):
    """``ssh`` is the captured server SSH source of an explicit SSH-controlled
    guide: no listener, no owner service, and typed operations on sibling
    channels. It is never inferred from a frame or from the platform alone.
    ``unattended`` is ``--_finish-setup`` with no terminal: it reaches only
    ``_completed`` or a refusal.
    ``early`` is ``--_finish-early`` beside it: the early pass of a team start's finish. It reaches only
    ``_team_finished`` or a refusal that writes nothing: a Launch's finish is never early, since its
    card says "once the team is running"."""
    from . import host_owner as console
    from ..active_config import read_current_config
    from ..git_update import read_update
    from ..plane.owner_setup import managed_setup, _continuation
    from ..config import load_host_jobs
    from ..plane.owner_service import service_command
    from ..plane.owner_source import fresh_owner_setup

    if early and (not unattended or consent is not None or terminal is not None):
        raise CommandFailure("conflict", "the early pass of a finish is the computer's own")
    retained = OwnerSetup(store).retained_state() if os.path.lexists(store.path) else None
    if retained and retained.state == "legacy_recovery_required":
        from ..plane.owner_setup import retained_fields
        raise CommandFailure("conflict", "historical sealed setup requires local recovery; no Git operation was inferred",
                             data=retained_fields(retained))
    package = managed_setup(paths.root)
    installation = package.installation
    record = read_update(installation)
    selected = os.path.lexists(paths.root / "state/config.json")
    # The one record a typed guide over the browser carrier may start again over: this approval's own
    # prepared Preview with nothing launched (its page closed before Launch). It goes on as a returning
    # run does. The SSH guide never needed a run alive between Preview and Launch.
    reopened = (record is not None and consent is not None and ssh is None
                and getattr(args, "finish_setup", None) is None
                and OwnerSetup(store).kept_preview(retained, record))
    if record is not None and not reopened and (not retained or retained.grant is None):
        from ..plane.team_start import named_start
        card = named_start(store, getattr(args, "finish_setup", None) or ())
        if card is not None:
            return _team_finished(args.finish_setup, paths, store, card, record, package,
                                  by="computer" if unattended else "page" if consent is not None else "terminal",
                                  **({"early": True} if early else {}))
    if early:
        # Only a team start has an early pass. A Launch's card says "once the team is running", so its
        # finish waits for that, and anything else has no finish at all: refused before any write.
        raise CommandFailure("conflict", "only a team start's finish has an early pass; nothing was allowed")
    if record is not None and not reopened:
        if (not retained or retained.grant is None or record.get("request_id") != retained.launch_id
                or record.get("config_fingerprint") != retained.launch_plan or record.get("phase") != "done"):
            raise _operation_retained(paths.root, retained, record)
        snapshot = read_current_config(paths.root, installation=installation, revision=record["target"])
        if snapshot != record.get("candidate_config"):
            raise CommandFailure("conflict", "current configuration differs from the original setup")
        return _completed(args, paths, store, terminal, retained, record, package,
                          **({"consent": consent} if consent is not None else {}),
                          **({"unattended": True} if unattended else {}))
    elif selected or retained and retained.launch_id is not None:
        raise CommandFailure("conflict", "guided setup cannot replace existing or unknown installation state")
    if getattr(args, "finish_setup", None) is not None or unattended:
        raise CommandFailure("conflict", "the original completed setup is unavailable; no replacement will be prepared")
    if not selected:
        fresh_owner_setup(paths.root, allow_absent=True)
    cli = installation.cli
    typed = {"consent": consent} if consent is not None else {}
    if ssh is not None and consent is None:
        raise CommandFailure("invalid_argument", "SSH-controlled setup is the typed guide only")
    if consent is None:
        _require_paired(store)  # before the questions
    carrier = {}
    if ssh is not None:
        from ..plane.owner_ssh import TRANSPORT
        carrier = {"transport": TRANSPORT}
    if consent is not None:
        if profile is None:
            raise CommandFailure("invalid_argument", "typed guide requires its fixed local profile")
        if ssh is not None and profile.runtime is None:
            raise CommandFailure("invalid_argument", "SSH-controlled setup requires the managed Mac runtime profile")
        profile.prepare_directories(consent, paths, **({"ssh_policy": True} if ssh is not None else {}))
        profile.prepare_provider(consent, paths)
        if ssh is not None:
            from ..plane.owner_ssh import MAC_TAILSCALE
            args.origin = _ssh_origin(ssh)  # logical key; never a claim of reachable HTTPS
            args.tailscale, args.tailscale_socket = MAC_TAILSCALE, ""
        else:
            args.origin = profile.origin()
            args.tailscale, args.tailscale_socket = LINUX_TAILSCALE, ""
        args.workspace_issuer, args.workspace_origin = _WORKSPACE_ORIGINS
        args.socket = paths.root / "state/owner/owner.sock"
        from ..plane.starter_team import guide_team_source
        source = guide_team_source()
        args.template, args.target_fleet, args.repository = source["template"], source["fleet"], None
        args.project_directory, args.account_directory = str(profile.project), str(profile.account)
        args.install_directory, args.provider_signin, args.managed_owner = profile.units, profile.provider, ssh is None
    config, approval = _configuration(args, paths, terminal, cli)
    if load_host_jobs()["plane-owner"].get("enroll", True) and approval.managed_owner is None:
        raise CommandFailure("conflict", "configured owner enrollment requires explicit --managed-owner handover")
    if consent is None:
        owner = _require_paired(store)  # the questions waited for a person: a pairing revoked meanwhile stops here too
    else:
        # No authority method is reached before the terminal's ancestry check.
        if not os.path.lexists(store.path):
            console._initialize_first_owner(paths, terminal, **typed)
        owner = store.current_grant()
    if (owner is None or not owner.active) and ssh is not None:
        # The browser begins pairing through its own typed SSH operation; the
        # same local confirmation as every other transport follows here.
        consent.state("pairing_ready", origin=config["origin"], **carrier)
        console._confirm_owner(paths, store, terminal, **typed)
    elif owner is None or not owner.active:
        direct = {**config, "workspace_issuer": None, "workspace_origin": None}
        command = service_command(paths.root, cli, direct)
        command += ["--bootstrap-pairing-origin", config["workspace_origin"]]
        with _serving(command, Path(config["socket"]), config["origin"], **typed):
            consent.state("pairing_ready", origin=config["origin"])
            console._confirm_owner(paths, store, terminal, **typed)
    owner = console._active_owner(store)
    console._describe(terminal, owner)
    if not selected and store.connected().preparation_state() != "ready":
        console._initialize_connected(store, terminal, prepare_workspace=True, **typed)
    approved = None
    recover = (_finish_after_disconnect(paths, store, lambda: approved)
               if consent is not None and ssh is None else nullcontext())
    if consent is not None and ssh is None:
        _take_over_orphan(store, Path(config["socket"]), consent,
                          lambda grant: _same_approval(grant, approval, installation, package))
    # The guide's record (held) is let go only after serving has drained, so a reopen waits for both.
    with recover, ExitStack() as held, (_ssh_waiting() if ssh is not None else
                   _serving(service_command(paths.root, cli, config), Path(config["socket"]), config["origin"], **typed)) as child:
        if not selected:
            workspace_state, binding = store.workspace().status()
            if workspace_state == "absent":
                _say(terminal, "In your signed-in browser choose Prepare local approval for this computer, then paste its code here.\n")
                if consent is not None:
                    consent.state("workspace_ready", origin=config["origin"], **carrier)
                console._confirm_workspace(store, terminal, owner, recover=True, **typed)
                workspace_state, binding = store.workspace().status()
            if (workspace_state != "active" or binding.issuer != config["workspace_issuer"]
                    or binding.operational_origin != config["workspace_origin"]):
                raise CommandFailure("conflict", "retained workspace differs or is inactive; inspect workspace-status; no binding was replaced")
            _say(terminal, "Retained workspace: " + json.dumps(asdict(binding), ensure_ascii=True) + "\n")
            entry, retained = retained, OwnerSetup(store).retained_state()
            if reopened and retained.state != "allowed":
                # The kept Preview's approval lapsed after the entry check: never ask to allow again.
                raise _operation_retained(paths.root, retained if retained.grant else entry, record)
            # A browser may retain this invocation's approved Launch as soon as
            # serving is ready. Entry checks already refused pre-existing work;
            # compare the same grant below, then use the normal handoff loop.
            if retained.state == "allowed":
                if not _same_approval(retained.grant, approval, installation, package):
                    raise CommandFailure("conflict", "retained setup approval differs; no grant was replaced")
                _say(terminal, "Matching setup approval retained without renewal.\n")
            else:
                approval.install_directory.mkdir(parents=True, exist_ok=True)
                console._allow_setup(approval, paths, store, terminal, expected_retained=retained, **typed)
        _say(terminal, "Local access prepared. Review and launch the exact prepared request in your browser; keep original receipt IDs.\n"
                       "Keep this terminal open through Preview. After Launch is retained, the guide drains and exits so the updater can proceed.\n")
        if terminal is not None:
            terminal.flush()
        setup = OwnerSetup(store)
        approved = setup.local() if not selected else None
        takeover = lambda: None  # a reopen of this approval asking this guide to stop
        if consent is not None:
            if ssh is None:
                takeover = _hold_guide_record(held, Path(config["socket"]), approved.generation)
            consent.state("preview_launch_ready", origin=config["origin"], generation=approved.generation, **carrier)
        try:
            while True:
                if consent is not None:
                    consent.check_cancel()
                if approved is not None:
                    retained = setup.retained_state()
                    handoff = _launch_handoff(setup, approved, retained)
                    if handoff is not None:
                        # Returning leaves _serving through its normal drain. Both
                        # the child and this guide must exit to release reader
                        # leases; never let imported owner code survive cutover.
                        status = shlex.join([str(cli), "--root", str(paths.root), "host", "update", "status", "--full", "--json"])
                        reconnect = ("No owner service is enrolled. After DONE, open a fresh authenticated SSH connection to this computer; do not launch again."
                                     if ssh is not None else
                                     "The approved managed connection will return at the same address; keep the original browser view open."
                                     if approved.managed_owner else "After DONE, reconnect without another setup: " + shlex.join(service_command(paths.root, cli, config)))
                        return CommandOutput({**handoff, **carrier}, lines=(
                                "Original Launch retained. Local owner serving drained; this guide exits so the updater can proceed.",
                                "Inspect the original operation: " + status,
                                "If interrupted, continue that same operation locally; do not launch again.",
                                reconnect))
                    if consent is not None and (retained.grant != approved or not retained.effective_active):
                        raise CommandFailure("conflict", "setup approval expired or changed; no grant was renewed")
                takeover()  # after the handoff check: a retained Launch is handed off, never taken over
                try:
                    child.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except KeyboardInterrupt:
            if consent is not None:
                from .owner_stdio import StdioRefused
                raise StdioRefused("interrupted_unknown") from None
            return CommandOutput({"state": "serving_stopped"}, lines=("Local foreground serving stopped; shutdown did not change approvals or stop the fleet.",))
        raise CommandFailure("unavailable", "local foreground owner stopped unexpectedly; no server or launch was retried")


def _computer_handoff(outcome, ids):
    """``computer_starting`` for a start under way; ``start_failed`` with core's line for one that stopped."""
    from .owner_stdio import StdioRefused
    if ids is None:  # A record gone since it was read: nothing to name.
        raise StdioRefused("unavailable")
    if outcome == "starting":
        return CommandOutput({"state": "computer_starting", "request_id": ids["request_id"],
                              "config_fingerprint": ids["config_fingerprint"], "target": ids["target"]})
    if outcome == "failed":
        raise StdioRefused("start_failed", data={"line": ids["line"], "request_id": ids["request_id"]})
    raise StdioRefused("unavailable")


def _computer_ready(paths, installation, profile, ssh, carrier, consent, *, wait=None):
    """``computer_ready`` once the started computer answers, never from a guide's own child.

    Over SSH nothing listens: the address is the server's own logical key. On
    Linux the lasting service must answer ``/owner`` on the socket its settings
    name, for the origin native Tailscale reads for this computer now, within
    ``READY_SECONDS``; otherwise ``service_silent``. An intent-first run gives its own
    ``wait``, and there it is ``start_failed``, which a page answers with its full sequence.
    """
    from ..config import load_host_jobs
    from ..git_update import read_update
    from .owner_stdio import StdioRefused
    if ssh is not None:
        return CommandOutput({"state": "computer_ready", "origin": _ssh_origin(ssh), **carrier})
    origin = profile.origin()
    owner = load_host_jobs()["plane-owner"]
    socket = owner.get("socket")
    if owner.get("enroll") is True and owner.get("origin") == origin and isinstance(socket, str):
        deadline = time.monotonic() + (READY_SECONDS if wait is None else wait)
        while True:
            consent.check_cancel()
            if _ready(Path(socket), origin):
                return CommandOutput({"state": "computer_ready", "origin": origin})
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
    if wait is None:  # Started, and its service doesn't answer: another try at the start is no cure.
        raise StdioRefused("service_silent")
    record = read_update(installation)
    raise StdioRefused("start_failed", data={"line": _NOT_READY,
                                             "request_id": record["request_id"] if record else None})


def _intent_first(paths, installation, profile, state, *, consent, ssh):
    """The intent-first run's own reads: what a page's status read and plain computer run checked first.

    A team or answer intent may be the first guide on a started computer, with ``binding_sha256`` null
    and no ``update_record``: the page read nothing before it. The prelude and the profile have checked
    the account against the page's account id, the installed source exactly at the page's revision
    (``revision_differs``), and the whole preparation receipt, whose binding the computer reads itself;
    a revision past the receipt's is admitted only by the settled record on disk. A retained
    setup approval or an unrecognised state has already refused ``use_full_guide``. Then here, in
    this order, before any card and writing nothing: ``not_here`` (not Linux, or over SSH),
    ``not_started``, ``use_full_guide`` while the update record is not settled (an update or a team
    launch under way, or one that stopped; not a refused change, ``settled_update``), and ``start_failed`` when the lasting
    service does not answer within ``INTENT_FIRST_READY_SECONDS`` as the plain run's ``computer_ready``
    requires. A page may answer any of
    these once with its full sequence."""
    from ..git_update import UpdateError, read_update, settled_update
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    from .owner_stdio import StdioRefused
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    try:
        record = read_update(installation)
    except (UpdateError, OSError, ValueError):
        raise StdioRefused("use_full_guide") from None
    if record is not None and not settled_update(record):
        raise StdioRefused("use_full_guide")
    _computer_ready(paths, installation, profile, None, {}, consent, wait=INTENT_FIRST_READY_SECONDS)


def _link_claude(paths, store, package, state, *, consent, profile, ssh, replace=False, signs_in=False, checked=None):
    """The computer run with the link intent: one link approval for Claude sign-ins on a started computer.

    Reached only when the start carries ``link_claude``, after the run's own admission (the
    guide's ``revision_differs`` against the active source, ``admitted_update``, ``use_full_guide``).
    It never answers ``computer_ready`` or ``computer_starting``, never refuses ``start_failed`` and
    sends no pairing or workspace state. These refusals are decided before any card, in this order:
    ``not_here`` (not Linux, or over SSH: Linux first; a Mac later through this same run),
    ``not_started``, ``already_linked``, then the sign-in lease probed from this process, whose memory
    proves nothing (``signin_live``, ``signin_unconfirmed``), ``busy`` (maintenance, or an update in
    the way), ``credential_present`` (an empty sign-in line in ``.env``) and ``environment_format``
    (a ``.env`` the sign-in cannot read). Then the started computer's own operator gate; ``setup_denied``
    without an active owner and workspace link; the
    ``install_provider`` card only when Claude is missing (its own refusals, ``provider_install_*``);
    the sign-in scope (its own refusal, after the install card when there was one); and the
    ``link_provider`` card, whose scope is details only; the writer's checks come after its yes, also
    that the owner and the link are still the ones from before the first card.
    A yes writes the approval (``LinkStore.write``, which checks again inside its transaction) and
    answers ``link_ready`` with its generation. A no or no answer writes nothing: ``declined`` or
    ``expired``. Every ending after this run installed Claude that writes no approval (a no, no
    answer, the scope's refusal, a writer's refusal, a signal or any other failure) is that ending's
    word prefixed ``installed_`` (``_installed_ending``), so the page can say Claude is installed.

    ``replace`` (the start's ``link_claude: "replace"``): the person asked for a new sign-in in place of the
    saved one, so neither ``already_linked`` nor ``credential_present`` refuses. The card then carries
    ``replaces: true``, and so does the approval; nothing is changed until the new sign-in is complete. With
    nothing saved, the card and the approval are the ordinary ones.

    ``signs_in`` (the start's ``"signin"`` or ``"signin_replace"``): the yes is for a sign-in over this very run,
    which stays open for it (``link_signin.py``) and answers ``claude_linked``. The card then also names the owner,
    the workspace and the website user, as the start card does, and ``earlier``: what is known of the last such
    sign-in, or null. One that still runs with no code handed over doesn't refuse ``signin_live``: the card names
    it and a yes ends it.
    """
    from .operator_check import operator_checked
    from .owner_stdio import StdioRefused
    from ..standalone.installation import InstallationError, _check_maintenance
    from ..plane.owner_access import AccessDenied
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    from ..plane.provider_signin import (LINK_SECONDS, LINK_UNUSED_SECONDS, LinkStore, ProviderSignin,
        SigninRefused, _names, approved_scope, check_scope, environment_linked, environment_ready,
        _TERMINAL, held_refusal, signin_running)
    root = paths.root
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    try:
        linked = environment_linked(root)
    except (SigninRefused, OSError):
        linked = False  # not linked; the .env checks below name what is wrong
    if linked and not replace:
        raise StdioRefused("already_linked")
    def current():
        with store._connection() as conn:
            return ProviderSignin._current(conn)[0] if "setup_provider" in _names(conn) else None
    links = LinkStore(store)
    earlier = links.earlier() if signs_in else None
    ends = None  # the attempt of another such run that a yes ends: no code was handed over under it
    if earlier is not None and earlier["state"] not in _TERMINAL and not earlier["code_sent"]:
        ends = earlier["attempt_id"]
    if ends is None and signin_running(root):
        refusal = held_refusal(root, current())
        if refusal == "signin_unconfirmed":
            # A begin elsewhere may have committed a new attempt since the row was read: decide from a fresh read.
            fresh = current()
            if fresh is None or fresh["state"] not in _TERMINAL:
                refusal = "signin_live"
        if refusal is not None:
            raise StdioRefused(refusal)
    try:
        _check_maintenance(package.installation, native=True)  # as begin checks it
    except InstallationError:
        raise StdioRefused("busy") from None
    replaces = {}  # {"replaces": True} on the card and the approval, only when there is a saved sign-in to replace
    try:
        try:
            environment_ready(root)
        except SigninRefused as exc:
            if not replace or exc.code != "credential_already_present":
                raise
            environment_ready(root, replaces=True)  # the lines after it are checked too
            replaces = {"replaces": True}
    except SigninRefused as exc:
        raise StdioRefused("credential_present" if exc.code == "credential_already_present"
                           else "environment_format") from None
    except OSError:
        raise StdioRefused("environment_format") from None
    operator_checked(root, checked)  # the started computer's gate, never a fresh computer's
    try:
        under = links.standing()  # from before the first card, so every yes was given under it
        named = {}
        if signs_in:
            from ..plane.owner_start import for_whom
            _, binding = store.workspace().status()
            if binding is None or links.connected._snapshot(binding) != under[1]:
                raise AccessDenied("setup_denied")
            named = {**for_whom(binding, "sign in to Claude on this computer" + (
                ", in place of the saved sign-in," if replaces else ""), "one sign-in, several tries"), "earlier": earlier}
    except AccessDenied as exc:
        raise StdioRefused(exc.code) from None
    attempted = getattr(profile, "_provider_attempted", False) is True
    profile.prepare_provider(consent, paths)
    installed = not attempted and getattr(profile, "_provider_attempted", False) is True  # this run installed Claude
    try:
        try:
            scope = approved_scope(profile.provider, root, str(profile.account))
        except SigninRefused as exc:
            raise StdioRefused(exc.code) from None
        consent.approve("link_provider", {"provider_signin": scope, "source_revision": package.source_revision,
                                          "unused_seconds": LINK_UNUSED_SECONDS, "seconds": LINK_SECONDS, **replaces, **named})
        consent.check_cancel()
        try:
            check_scope(scope, root)  # the approved card names what is written
            approval = links.write(scope, under=under, **replaces, **({"over_run": True, "ends": ends} if signs_in else {}))
        except AccessDenied as exc:
            raise StdioRefused(exc.code) from None
    except BaseException as exc:
        if not installed:
            raise
        raise StdioRefused(_installed_ending(exc)) from exc
    if signs_in:
        from .link_signin import sign_in
        return CommandOutput(sign_in(consent, links, approval))
    return CommandOutput({"state": "link_ready", "generation": approval.generation})


def _team_run(paths, store, package, state, team, *, consent, ssh, checked=None):
    """The computer run with the team intent (``start_team``): the first team on a started computer,
    through ``plane/team_start.py``, or the goal of one whose finish never sent it.

    Reached only after the run's own admission, as the link intent is. Refused first ``not_here`` (not
    Linux, or over SSH), ``not_started``, then ``team_start_failed`` when ``team_state`` reads
    ``failed``: that start needs help this run cannot give. Only when all that is left of it is the team
    file the person had changed (``kept_file``), ``again`` in the intent passes over it: the plan marks that
    start cleared, the file stays, and the card names it. With a goal, a start launching refuses
    ``busy`` and a team already added or running ``team_exists``, before any plan (whose clearing writes);
    then ``plan_team``'s refusals follow in its order (``not_started``, ``not_linked``, ``team_exists``,
    ``busy``, ``use_full_guide``, ``setup_denied``, ``goal_format``, ``project_exists``: no free project
    name); then the
    ``start_team`` card, which is the plan's whole card with its plan id and expiry, and whose answer
    carries the name the team will see; then ``start_team``'s (``preview_lapsed``, also for a project name taken since the plan,
    ``project_unavailable`` and the same admission again). A yes answers ``team_starting`` with the addition's request id. No
    yes leaves the plan cleared.

    Without a goal (``{}``) the computer's own state decides, so each press gets the card of what it
    will do: on ``goal_unsent`` or ``unfinished`` the finish of a team that runs (``_finish_team``); otherwise the same
    refusals and the same ``start_team`` card for a team with no goal (its ``goal`` null), whose team
    file has no mission and whose lead asks the person what to work on. That start sends
    nothing on the person's behalf.

    With ``choices`` and the website's ``team_id`` (``again`` means the same here) it starts the team a person put
    together (``team_start.plan_choices``), and never finishes an earlier start: another that waits for its finish refuses
    ``earlier_start_unfinished``. A start of this very ``team_id`` that still stands refuses ``already_started``
    with the ``team`` it is here and where its ``start`` is: ``launching``, ``unfinished`` or ``running``. A refusal of the choices is
    ``team_choices.py``'s code, with its ``field``, ``bot`` and ``team`` where it names them. The answer
    also carries the ``team_id`` and the ``team``."""
    from .owner_stdio import StdioRefused
    from ..plane import team_start
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    from ..team_choices import ChoicesRefused
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    asked = {key: team[key] for key in ("choices", "team_id")} if "choices" in team else None
    try:
        current = team_start.team_state(store, package.installation)
        if current["state"] == "failed" and not ("kept_file" in current and team.get("again")):
            raise StdioRefused("team_start_failed")
        if not asked and "goal" not in team and current["state"] in ("goal_unsent", "unfinished"):
            return _finish_team(paths, store, package, current, consent=consent, checked=checked)
        if asked and current["state"] != "failed":  # one that failed and is passed over doesn't stand any more
            _not_yet_started(store, current, asked["team_id"])
        if current["state"] == "launching":
            raise StdioRefused("busy")
        if state == "team_added" or current["state"] in ("goal_unsent", "unfinished", "running"):
            raise StdioRefused("team_exists")
        goal = team.get("goal")
        plan = (team_start.plan_choices(store, asked, checked=checked) if asked
                else team_start.plan_team(store, goal, checked=checked))
        try:
            alias = consent.approve("start_team", {**plan["card"], "plan_id": plan["plan_id"],
                                                   "expires_at": plan["expires_at"]}, expires_at=plan["expires_at"],
                                    **({"long": True} if asked else {}))
            consent.check_cancel()
            ids = team_start.start_team(store, plan["plan_id"], plan["fingerprint"], goal, alias, plan["project"],
                                        **({"asked": asked} if asked else {}))
        except BaseException:  # no yes, or a start that refused: nothing started, so no plan is kept
            team_start.discard_plan(store, plan["plan_id"])
            raise
    except ChoicesRefused as exc:
        raise StdioRefused(exc.code, data={key: value for key in ("field", "bot", "team")
                                           if (value := getattr(exc, key)) is not None}) from None
    except AccessDenied as exc:
        raise StdioRefused(exc.code) from None
    return CommandOutput({"state": "team_starting", "request_id": ids["request_id"],
                          **({"team_id": asked["team_id"], "team": plan["team"]} if asked else {})})


def _not_yet_started(store, current, team_id):
    """Refuses a team made from choices when the computer's start (``current``, ``team_state``'s) is this very team's,
    or still waits for its finish."""
    from .owner_stdio import StdioRefused
    from ..plane import team_start
    card = team_start.recorded_start(store, current["request_id"]) if "request_id" in current else None
    if card is None:
        return
    if card.start.get("team_id") == team_id:
        raise StdioRefused("already_started", data={"team": card.fleet, "start": current["state"]})
    if current["state"] in ("goal_unsent", "unfinished"):
        raise StdioRefused("earlier_start_unfinished", data={"team": card.fleet})


def _can_finish(store, package, card, record):
    """Whether the person's finish of the team start ``card`` may run under ``record``, the computer's
    current update. Reads only: a no saves nothing, so the start keeps waiting.

    Always: the owner and the workspace link are the ones the start was approved under. Under a later
    update than the start's own also: that update settled (``settled_update``) at the installed revision,
    and the committed configuration still has this team, from the same team file."""
    from ..git_update import settled_update
    with store._connection() as conn:
        if card.stands(conn) is not None:
            return False
    if record["request_id"] == card.request_id:
        return True  # ``_team_finished`` checks the start's own record
    return (settled_update(record) and package.source_revision == record["target"]
            and card.committed(package.installation) is True)


def _finish_team(paths, store, package, current, *, consent, checked=None):
    """The team intent with no goal on ``goal_unsent``: send the goal of a team that runs with its goal
    unsent; on ``unfinished`` (a start with no goal) finish it: the person and the team can then message
    each other, and nothing is sent.

    Only on ``goal_unsent`` or ``unfinished``; otherwise ``busy`` (``launching``), ``team_exists`` (``running``) or
    ``no_team``. Then ``goal_unsendable``, before the card or after its yes, when ``_can_finish`` says no,
    when the computer's update changed while the card was open, or when the goal could not go and still
    waits: the same run may work later. A later update is no reason by itself, and
    never sends anything without this card's yes. The ``finish_team`` card shows the
    start's request id, team, goal (null for none) and name, as its row recorded them, and ``answers`` when
    the start's own card had it; the answer must carry that same name. On a yes the page's finish runs from the start's own row (``_team_finished``, or
    ``_start_finished`` under a later update, ``by="page"``): nothing of the finish comes from the page. It answers ``team_running``, or ``busy``
    when another finish holds the start's lock."""
    from .operator_check import operator_checked
    from .owner_stdio import StdioRefused
    from ..git_update import read_update
    from ..plane import team_start
    if current["state"] not in ("goal_unsent", "unfinished"):
        refusal = {"launching": "busy", "running": "team_exists"}.get(current["state"], "no_team")
        raise StdioRefused(refusal)
    request_id = current["request_id"]
    record = read_update(package.installation)
    card = team_start.recorded_start(store, request_id)
    if card is None or record is None or not _can_finish(store, package, card, record):
        raise StdioRefused("goal_unsendable")
    operator_checked(paths.root, checked)
    alias = consent.approve("finish_team", {"request_id": request_id, "fleet": card.fleet,
                                            "goal": card.start["goal"], "alias": card.alias,
                                            **({"answers": True} if card.answers else {})})
    if alias != card.alias:
        raise StdioRefused("invalid_request")
    consent.check_cancel()
    # Again: the update, the owner or the link may have changed while the card was open.
    if read_update(package.installation) != record or not _can_finish(store, package, card, record):
        raise StdioRefused("goal_unsendable")
    if record["request_id"] == request_id:
        binding = [card.plan_id, request_id, record["config_fingerprint"], record["target"]]
        finished = _team_finished(binding, paths, store, card, record, package, by="page")
    else:
        finished = _start_finished(paths, store, card, record, by="page")
    messages = finished.data["messages"]
    if messages.get("state") == "in_progress":
        raise StdioRefused("busy")
    if (messages.get("goal") or {}).get("state") == "pending":  # an update came just before the send
        raise StdioRefused("goal_unsendable")
    return CommandOutput({"state": "team_running", "request_id": request_id})


def _answer_run(paths, store, package, state, answer, *, consent, ssh, checked=None):
    """The computer run with the answer intent (``answer``: ``{"permission_id", "decision"}``): one team
    request, answered from the workspace on one confirmation.

    Reached only after the run's own admission, as the team intent is. Refused first ``not_here`` (not
    Linux, or over SSH) and ``not_started``; then, before any card and in this order, ``no_team``,
    ``request_gone``, ``not_waiting``, ``no_alias``, ``request_unreadable``, ``branch_moved`` (a merge
    asked a yes) and ``busy``. A yes shows one card, built only from this computer's records
    (``plane/team_answer.py``); on its yes the answer is recorded under the team's name and the lead is
    told. Beside a merge's card, while it is open and if the page asked for them (``pictures``), go the pictures of its
    page (``page_picture.beside``); they decide nothing, no answer waits for them, and they end with the card.
    A no on that card that names the person as a yes does is recorded as a "Not yet"; without the name
    the card is only closed (``declined``) and the request still waits. A "Not yet" asked for from the start shows
    no card and records a decline. The run never does the approved work, and reads or writes no standing grant.
    ``checked`` is the admission's operator check, if it made one."""
    from .operator_check import operator_checked
    from .owner_stdio import Declined, StdioRefused
    from .. import page_picture
    from ..plane import team_answer
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    checked = operator_checked(paths.root, checked)
    permission_id, decision = answer["permission_id"], answer["decision"]
    try:
        plan = team_answer.plan_answer(store, package, permission_id, decision, checked=checked)
        if plan.card is not None:
            beside = page_picture.beside(paths.root, *plan.merges) if plan.merges is not None and "pictures" in answer else None
            try:
                alias = consent.approve("answer_request", plan.card, expires_at=plan.expires_at, beside=beside)
            except Declined as no:
                alias, plan = no.alias, plan.no()
            finally:
                if beside is not None:
                    beside.close()
            if alias != plan.alias:
                raise StdioRefused("invalid_request")
            consent.check_cancel()
            plan.stands()
        recorded = team_answer.answer(store, package, plan)
    except AccessDenied as exc:
        raise StdioRefused(exc.code) from None
    return CommandOutput({"state": "answered", **recorded})


def _project_run(paths, store, package, state, project, *, consent, ssh, checked=None):
    """The computer run with the project intent (``project``: ``{"intent", "fleet", "name"}``): one change
    to one team's projects, on one card of the intent's name (``add_project``, ``new_project`` or
    ``remove_project``), through ``plane/team_projects.py``.

    Reached only after the run's own admission, as the answer intent is. Refused first ``not_here``
    (not Linux, or over SSH) and ``not_started``; then the started computer's operator gate; then
    ``plan_change``'s refusals in its order, before any card. The card shows the team, the project,
    its origin, the team's projects after the change and every bot that restarts with what it is at, this
    team's first; it names no person. The yes binds the card itself: its digest is recomputed from the card. On its yes:
    the change still stands (``preview_lapsed``, ``copy_differs``, or ``unreadable``);
    a New makes its guarded repository and an Add guards its own (``project_unavailable``), before the
    update lock; then the reviewed updater dispatches the change and answers ``projects_changing`` with
    its request id, without waiting for the restart. ``project_in_use`` carries the open work's task
    title. Once a repository was made or guarded, any later ending is that ending's code prefixed
    ``ready_``: the project is ready, but the team's projects did not change. No grant is read or
    written: the card's yes is the only authority.
    """
    from ..plane import team_projects
    return _change_run(paths, state, lambda: team_projects.plan_change(
        store, package, project["intent"], project["fleet"], project["name"]), consent=consent, ssh=ssh, checked=checked)


def _settings_run(paths, store, package, state, asked, *, consent, ssh, checked=None):
    """The computer run with the settings intent (``settings``: ``{"fleet", "target", "set"}``): the name or the mission
    of one team, or of one of its bots, or that bot's voice or model, changed on one ``change_settings`` card, through
    ``plane/team_settings.py``.

    Reached only after the run's own admission, as the answer intent is. Refused first ``not_here`` (not Linux, or
    over SSH) and ``not_started``; then the started computer's operator gate; then ``plan_settings``'s refusals in its
    order. The card shows each changed field before and after, and every bot that restarts with what it is at. The yes binds
    the card itself. The owner and the workspace link must still be the card's (``preview_lapsed``); then the reviewed
    updater dispatches the change and answers ``settings_changing`` with its request id, without waiting for the bots."""
    from ..plane import team_settings
    return _change_run(paths, state, lambda: team_settings.plan_settings(
        store, package, asked["fleet"], asked["target"], asked["set"]), consent=consent, ssh=ssh, checked=checked)


def _bot_run(paths, store, package, state, asked, *, consent, ssh, checked=None):
    """The computer run with the new-bot intent (``add_bot``: ``{"fleet", "bot"}``, the bot as ``{"from", "name", "voice",
    "model", "job"}``, and ``project`` where the person named the team's first one): one more bot for one team, on one
    ``add_bot`` card, through ``plane/team_bot.py``.

    Refused, asked, bound and dispatched as the settings intent is, with ``plan_bot``'s refusals in its order;
    ``team_file_differs`` carries the bot and the place. The card
    says who the bot is, what it may do and asks first, what another bot may do because of it, which project the team gets
    with it, and which bots restart with what each is at. That project is made as a New's is, and ``ready_`` stands before
    a later ending in the same way. The answer is ``bot_joining`` with the change's request id."""
    from ..plane import team_bot
    return _change_run(paths, state, lambda: team_bot.plan_bot(
        store, package, asked["fleet"], asked["bot"], asked.get("project")), consent=consent, ssh=ssh, checked=checked)


def _lead_run(paths, store, package, state, asked, *, consent, ssh, checked=None):
    """The computer run with the lead intent (``set_lead``: ``{"fleet", "lead"}``): another bot of one team runs it from now
    on, on one ``set_lead`` card, through ``plane/team_lead.py``.

    Refused, asked, bound and dispatched as the settings intent is, with ``plan_lead``'s refusals in its order;
    ``team_file_differs`` carries the bot and the place, ``request_waits`` the task's title. The card says what each of the
    two may do more or no longer, how much work is open, which requests have to be asked again, and which bots restart with
    what each is at. The answer is ``lead_changing`` with the change's request id."""
    from ..plane import team_lead
    return _change_run(paths, state, lambda: team_lead.plan_lead(store, package, asked["fleet"], asked["lead"]),
                       consent=consent, ssh=ssh, checked=checked)


def _off_run(paths, store, package, state, asked, *, consent, ssh, checked=None):
    """The computer run with the off intent (``take_off``: ``{"fleet", "bot"}``): one bot leaves a team whose bots are all
    stopped, on one ``take_off`` card, through ``plane/team_off.py``.

    Refused, asked, bound and dispatched as the lead intent is, with ``plan_off``'s refusals in its order. The card says what
    the bot did, who may do more or no longer, how much of its work is open, what is taken back, what stays on the computer,
    and which bots of other teams restart. The answer is ``bot_leaving`` with the change's request id."""
    from ..plane import team_off
    return _change_run(paths, state, lambda: team_off.plan_off(store, package, asked["fleet"], asked["bot"]),
                       consent=consent, ssh=ssh, checked=checked)


def _change_run(paths, state, plan, *, consent, ssh, checked=None):
    """One change of a team on one card of its own: the ``team_projects.CardChange`` that ``plan()`` works out. A refusal
    says more in its ``data`` where it has some."""
    from .operator_check import operator_checked
    from .owner_stdio import StdioRefused
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    operator_checked(paths.root, checked)
    ready = False
    try:
        change = plan()
        consent.approve(change.action, change.card, expires_at=change.expires_at, long=True)
        approved = getattr(consent, "approved_proposal", None)
        change.approved(*(approved() if callable(approved) else (None, None)))
        consent.check_cancel()
        change.stands()
        ready = change.prepare()
        return CommandOutput(change.apply())
    except BaseException as exc:
        if isinstance(exc, AccessDenied):
            data = getattr(exc, "data", None)
            if not ready or data or exc.code == "change_unconfirmed":
                raise StdioRefused(exc.code, data=data) from None
            exc = StdioRefused(exc.code)
        if not ready:
            raise
        raise StdioRefused(_installed_ending(exc, prefix="ready_")) from None


def _team_running_run(paths, store, package, state, asked, *, consent, ssh, checked=None):
    """The computer run with the running-team intent (``run_team``: ``{"fleet", "do"}``): one whole team
    stopped, its stop taken back, or started again, through ``plane/team_running.py``.

    Reached only after the run's own admission, as the answer intent is. Refused first ``not_here`` (not
    Linux, or over SSH) and ``not_started``; then the started computer's operator gate; then
    ``plan_running``'s refusals in its order. A stop shows one ``stop_team`` card; its yes says whether to
    cut the bots off. The owner, the workspace link and the configuration must still be the card's
    (``preview_lapsed``); then the stop is written down for every bot (``not_recorded``) and tried, and
    the answer names what became of each. A start shows one ``start_again`` card, and after the same check
    a process of its own runs the command (``not_handed_over``). No card where nothing is left to approve,
    and none for taking a stop back."""
    from .operator_check import operator_checked
    from .owner_stdio import StdioRefused
    from ..plane import team_running
    from ..plane.owner_setup import _linux
    from ..plane.owner_source import STARTED
    if ssh is not None or not _linux():
        raise StdioRefused("not_here")
    if state not in STARTED:
        raise StdioRefused("not_started")
    operator_checked(paths.root, checked)
    try:
        plan = team_running.plan_running(store, package, asked["fleet"], asked["do"])
        if plan.said is not None:
            return CommandOutput(plan.said)
        if plan.card is None:
            return CommandOutput(plan.keep())
        starts = plan.do == team_running.START
        now = consent.approve("start_again" if starts else "stop_team", plan.card, expires_at=plan.expires_at)
        consent.check_cancel()
        plan.stands()
        return CommandOutput(plan.start() if starts else plan.stop(now))
    except AccessDenied as exc:
        raise StdioRefused(exc.code) from None


def _installed_ending(exc, prefix="installed_"):
    """A link run's ending after it installed Claude and wrote no approval: ``installed_`` and the word
    the run would have ended with otherwise (``owner_stdio.dispatch``'s mapping), within the client's
    code pattern; ``installed_internal_error`` for anything else. A project run's ending after it made
    or guarded a repository is the same with ``prefix`` ``ready_``."""
    import re
    from .owner_stdio import StdioRefused
    from ..plane.owner_access import AccessDenied, AccessUnavailable
    if isinstance(exc, StdioRefused) and not exc.data:
        code = exc.code
    elif isinstance(exc, CommandFailure):
        code = exc.error.code
    elif isinstance(exc, (AccessDenied, AccessUnavailable, OSError, ValueError, ImportError, TimeoutError)):
        code = "unavailable"
    elif isinstance(exc, (EOFError, KeyboardInterrupt)):
        code = "cancelled"  # a signal: interrupted() turns SIGTERM and SIGHUP into KeyboardInterrupt
    else:
        code = "internal_error"
    return prefix + (code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,86}", code) else "internal_error")


def run_computer(args, paths, store, *, consent, profile, ssh=None):
    """The computer run: the cards that add a computer, then its start; and the way back into it.

    By phase 1's ``start_state``: ``other``, or a first-team approval or Launch
    retained by today's guide, refuses ``use_full_guide`` and writes nothing.
    ``started``, and ``team_added`` (a team start added its first team), ask
    nothing and answer ``computer_ready``. ``starting`` asks
    nothing and dispatches nothing: it reads the start and answers
    ``computer_starting`` or ``start_failed``. ``fresh`` asks the folders card,
    pairing, one storage card and the workspace link, each only if an earlier
    run has not, drains its own listener, then asks the start card and
    dispatches. It never waits for the updater and never continues a record:
    its exit is what lets the updater proceed, so it never answers
    ``computer_ready`` in the process that dispatched a start. No Claude card is
    asked without the link intent (``args.link_claude``, only ever ``True``; ``args.replace_claude`` and ``args.link_signin`` beside it),
    which goes to ``_link_claude`` instead, and no team card without the team
    intent (``args.start_team``, a dict), which goes to ``_team_run``, no answer card without the
    answer intent (``args.answer``, a dict), which goes to ``_answer_run``, and no project card
    without the project intent (``args.project``, a dict), which goes to ``_project_run``. The
    running-team intent (``args.run_team``, a dict) goes to ``_team_running_run``, the settings intent
    (``args.settings``, a dict) to ``_settings_run``, the new-bot intent (``args.add_bot``, a dict) to ``_bot_run``, the
    lead intent (``args.set_lead``, a dict) to ``_lead_run`` and the off intent (``args.take_off``, a dict) to ``_off_run``. A start carries at most one. ``ssh`` is as for ``run``. ``args.intent_first`` (only ever ``True``) is a
    start with no binding: only with one of these intents but the link's, after ``_intent_first``'s
    checks.
    """
    from . import host_owner as console
    from .owner_setup_consent import admitted_update, own_update
    from .owner_stdio import StdioRefused
    from ..config import load_host_jobs
    from ..plane import owner_start
    from ..plane.owner_service import service_command
    from ..plane.owner_setup import managed_setup
    from ..plane.owner_source import STARTED, start_state
    if consent is None or profile is None:
        raise CommandFailure("invalid_argument", "the computer run is the typed guide only")
    if ssh is not None and profile.runtime is None:
        raise CommandFailure("invalid_argument", "SSH-controlled setup requires the managed Mac runtime profile")
    package = managed_setup(paths.root)
    installation = package.installation
    first = getattr(args, "intent_first", False) is True
    # Admission at the installed revision: the profile checked it; the run checks it again.
    if profile.receipt_revision != package.source_revision:
        admitted_update(installation, profile.receipt_revision, package.source_revision,
                        own_update(installation) if first else getattr(args, "update_record", None))
    retained = OwnerSetup(store).retained_state() if os.path.lexists(store.path) else None
    if retained is not None and (retained.state != "absent" or retained.launch_id is not None):
        raise StdioRefused("use_full_guide")
    state = start_state(paths.root, installation)
    if state == "other":
        raise StdioRefused("use_full_guide")
    team = getattr(args, "start_team", None)
    team = team if type(team) is dict else None  # anything else is no intent, as for the link
    answer = getattr(args, "answer", None)
    answer = answer if type(answer) is dict else None
    project = getattr(args, "project", None)
    project = project if type(project) is dict else None
    running = getattr(args, "run_team", None)
    running = running if type(running) is dict else None
    settings = getattr(args, "settings", None)
    settings = settings if type(settings) is dict else None
    more = getattr(args, "add_bot", None)
    more = more if type(more) is dict else None
    leads = getattr(args, "set_lead", None)
    leads = leads if type(leads) is dict else None
    leaves = getattr(args, "take_off", None)
    leaves = leaves if type(leaves) is dict else None
    intents = sum(intent is not None for intent in (team, answer, project, running, settings, more, leads, leaves))
    if intents + (getattr(args, "link_claude", False) is True) > 1:
        raise StdioRefused("invalid_request")
    if first:
        if not intents:
            raise StdioRefused("invalid_request")
        _intent_first(paths, installation, profile, state, consent=consent, ssh=ssh)
    kept = {"checked": args.operator_check} if hasattr(args, "operator_check") else {}  # the admission's
    if getattr(args, "link_claude", False) is True:
        return _link_claude(paths, store, package, state, consent=consent, profile=profile, ssh=ssh,
                            replace=getattr(args, "replace_claude", False) is True,
                            signs_in=getattr(args, "link_signin", False) is True, **kept)
    if team is not None:
        return _team_run(paths, store, package, state, team, consent=consent, ssh=ssh, **kept)
    if answer is not None:
        return _answer_run(paths, store, package, state, answer, consent=consent, ssh=ssh, **kept)
    if project is not None:
        return _project_run(paths, store, package, state, project, consent=consent, ssh=ssh, **kept)
    if running is not None:
        return _team_running_run(paths, store, package, state, running, consent=consent, ssh=ssh, **kept)
    if settings is not None:
        return _settings_run(paths, store, package, state, settings, consent=consent, ssh=ssh, **kept)
    if more is not None:
        return _bot_run(paths, store, package, state, more, consent=consent, ssh=ssh, **kept)
    if leads is not None:
        return _lead_run(paths, store, package, state, leads, consent=consent, ssh=ssh, **kept)
    if leaves is not None:
        return _off_run(paths, store, package, state, leaves, consent=consent, ssh=ssh, **kept)
    carrier = {}
    if ssh is not None:
        from ..plane.owner_ssh import TRANSPORT
        carrier = {"transport": TRANSPORT}
    if state in STARTED:
        return _computer_ready(paths, installation, profile, ssh, carrier, consent)
    if state == "starting":
        # Core's read-only reader: it asks no card and dispatches nothing, even
        # when the record is gone by the time it reads.
        outcome, ids = owner_start._progress(paths.root, installation)
        if outcome == "started":  # Finished since it was read; this run dispatched nothing.
            return _computer_ready(paths, installation, profile, ssh, carrier, consent)
        return _computer_handoff(outcome, ids)
    if line := waiting_team_file(paths.root):  # Before any card: the start would refuse after the last one.
        raise StdioRefused("start_failed", data={"line": line, "request_id": None})
    typed = {"consent": consent}
    profile.prepare_directories(consent, paths, **({"ssh_policy": True} if ssh is not None else {}))
    if ssh is not None:
        from ..plane.owner_ssh import MAC_TAILSCALE
        args.origin = _ssh_origin(ssh)  # logical key; never a claim of reachable HTTPS
        args.tailscale, args.tailscale_socket = MAC_TAILSCALE, ""
    else:
        args.origin = profile.origin()
        args.tailscale, args.tailscale_socket = LINUX_TAILSCALE, ""
    args.workspace_issuer, args.workspace_origin = _WORKSPACE_ORIGINS
    args.socket = paths.root / "state/owner/owner.sock"
    cli = installation.cli
    config = _serving_configuration(args, paths, None, cli)
    # On Linux the lasting service's settings; built fresh by every run, so a
    # run after a failed start never reuses an old plan.
    plan = _owner_override_plan(paths.root, config) if ssh is None else None
    if load_host_jobs()["plane-owner"].get("enroll", True) and plan is None:
        raise CommandFailure("conflict", "configured owner enrollment requires explicit --managed-owner handover")
    if not os.path.lexists(store.path):
        console._initialize_first_owner(paths, None, **typed)
    owner = store.current_grant()
    if (owner is None or not owner.active) and ssh is not None:
        consent.state("pairing_ready", origin=config["origin"], **carrier)
        console._confirm_owner(paths, store, None, **typed)
    elif owner is None or not owner.active:
        direct = {**config, "workspace_issuer": None, "workspace_origin": None}
        command = service_command(paths.root, cli, direct) + ["--bootstrap-pairing-origin", config["workspace_origin"]]
        with _serving(command, Path(config["socket"]), config["origin"], **typed):
            consent.state("pairing_ready", origin=config["origin"])
            console._confirm_owner(paths, store, None, **typed)
    owner = console._active_owner(store)
    if store.connected().preparation_state() != "ready":
        console._initialize_link_storage(store, None, **typed)
    workspace_state, binding = store.workspace().status()
    if workspace_state == "absent":
        with (_ssh_waiting() if ssh is not None else
              _serving(service_command(paths.root, cli, config), Path(config["socket"]), config["origin"], **typed)):
            consent.state("workspace_ready", origin=config["origin"], **carrier)
            console._confirm_workspace(store, None, owner, recover=True, **typed)
        workspace_state, binding = store.workspace().status()
    if (workspace_state != "active" or binding.issuer != config["workspace_issuer"]
            or binding.operational_origin != config["workspace_origin"]):
        # It ended, it is from an earlier pairing, or it is another website's. It is never replaced here.
        raise StdioRefused("workspace_link_differs")
    # The guide's own listener is drained above; the lasting service may now take the socket.
    outcome, ids = owner_start.start(paths, store, None, consent=consent, owner_plan=plan,
                                     directory=profile.units)
    if outcome == "started":  # Started by another run meanwhile; this one dispatched nothing.
        raise StdioRefused("unavailable")
    return _computer_handoff(outcome, ids)
