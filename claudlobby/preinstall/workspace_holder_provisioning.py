"""Fixed operator installation contract for one private workspace holder.

Run provisioning only from the trusted application distribution. The service
account is reserved for the connector and entry units and has no shell, other
jobs, login credentials, or independent LocalAPI operator.
"""

from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import tempfile

from ..plane.workspace_assertion import _canonical_uuid, _origin, _unique_object
from .workspace_trial_units import CONNECTOR, CONNECTOR_STATE, ENTRY, ENTRY_SOCKET, _publish_unit, unit_plan

HOLDER_MANIFEST = Path("/etc/claudlobby/workspace-holder.json")
_HOLDER_SOCKET = Path("/run") / CONNECTOR / "tailscaled.sock"
_NOLOGIN = {"/sbin/nologin", "/usr/sbin/nologin", "/bin/false", "/usr/bin/false"}


@dataclass(frozen=True)
class ManagedConsentConfig:
    issuer: str
    subject: str
    workspace_id: str
    operational_origin: str
    entry_origin: str

    def __post_init__(self):
        if (not all(_origin(origin, False) for origin in self.origins)
                or len(set(self.origins)) != 3
                or not all(_canonical_uuid(value) for value in (self.subject, self.workspace_id))):
            raise ValueError("managed consent requires one locally provisioned workspace")

    @property
    def connector_socket(self):
        return str(_HOLDER_SOCKET)

    @property
    def origins(self):
        return self.issuer, self.operational_origin, self.entry_origin

    @property
    def workspace(self):
        return {"issuer": self.issuer, "subject": self.subject, "workspace_id": self.workspace_id}


def _require(condition):
    if not condition:
        raise ValueError("workspace holder custody unavailable")


def _trusted_directory(path):
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)


def _account(name):
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        raise ValueError("workspace holder service account is unavailable") from None
    _require(account.pw_uid > 0 and account.pw_gid > 0 and account.pw_shell in _NOLOGIN)
    return account.pw_uid, account.pw_gid


def _identity(info):
    return info.st_dev, info.st_ino


def _private_stat(path, uid, gid, kind, mode=None):
    info = path.lstat()
    _require(kind(info.st_mode) and (info.st_uid, info.st_gid) == (uid, gid)
             and (mode is None or stat.S_IMODE(info.st_mode) == mode))
    return info


def _read(path):
    _trusted_directory(path.parent)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                 and stat.S_IMODE(info.st_mode) == 0o440 and info.st_nlink == 1)
        raw = source.read(4097)
    _require(len(raw) <= 4096)
    return json.loads(raw, object_pairs_hook=_unique_object), info


def _manifest_config(value):
    try:
        return ManagedConsentConfig(**value)
    except TypeError:
        raise ValueError("invalid workspace holder configuration") from None


@dataclass(frozen=True)
class InstalledHolder:
    config: ManagedConsentConfig
    service_account: str
    uid: int
    gid: int
    manifest_identity: tuple[int, int]
    state_identity: tuple[int, int]

    def require_current(self):
        _require(load_installed_holder() == self)
        _trusted_directory(_HOLDER_SOCKET.parent.parent)
        _private_stat(_HOLDER_SOCKET.parent, self.uid, self.gid, stat.S_ISDIR, 0o700)
        _private_stat(_HOLDER_SOCKET, self.uid, self.gid, stat.S_ISSOCK)


def _installed(manifest, info, *, check_process):
    _require(type(manifest) is dict and set(manifest) == {"account", "scope", "state"})
    service = manifest["account"]
    _require(type(service) is dict and set(service) == {"name", "uid", "gid"}
             and type(service["name"]) is str and type(service["uid"]) is int and type(service["gid"]) is int)
    account = service["name"]
    uid, gid = _account(account)
    _require((service["uid"], service["gid"]) == (uid, gid) and info.st_gid == gid)
    state = manifest["state"]
    _require(type(state) is list and len(state) == 2 and all(type(i) is int and i > 0 for i in state))
    if check_process:
        _require(os.getuid() == os.geteuid() == uid and os.getgid() == os.getegid() == gid)
    _trusted_directory(CONNECTOR_STATE.parent)
    actual = _private_stat(CONNECTOR_STATE, uid, gid, stat.S_ISDIR, 0o700)
    _require(list(_identity(actual)) == state)
    return InstalledHolder(_manifest_config(manifest["scope"]), account, uid, gid, _identity(info), tuple(state))


def load_installed_holder():
    """Load authority from the administrator's only supported manifest path."""
    return _installed(*_read(HOLDER_MANIFEST), check_process=True)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stage(path, value, gid):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".holder-stage-", delete=False) as output:
        temporary = Path(output.name)
        try:
            os.fchown(output.fileno(), 0, gid)
            os.fchmod(output.fileno(), 0o440)
            output.write(json.dumps(value, separators=(",", ":")).encode("ascii"))
            output.flush()
            os.fsync(output.fileno())
            os.replace(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _ensure_manifest_directory(directory):
    _trusted_directory(directory.parent)
    if not os.path.lexists(directory):
        # Keep the umask-masked inode at a staging name until its final
        # permissions are set. Never chmod an existing canonical directory.
        with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".holder-config-") as staged:
            staged = Path(staged)
            staged.chmod(0o755)
            _sync_directory(staged)
            try:
                _publish_unit(staged, directory)
            except FileExistsError:
                pass
            else:
                _sync_directory(directory.parent)
    _trusted_directory(directory)
    _require(bool(directory.lstat().st_mode & 0o001))


def _ensure_lock(path):
    if os.path.lexists(path):
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".holder-lock-", delete=False) as staged:
        temporary = Path(staged.name)
        try:
            # The mode change applies only to the new inode, even if
            # another installer publishes its own lock before we do.
            os.fchmod(staged.fileno(), 0o600)
            os.fsync(staged.fileno())
            try:
                _publish_unit(temporary, path)
            except FileExistsError:
                pass
            else:
                _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def provision_installed_holder(*, service_account, issuer, subject, workspace_id, operational_origin, entry_origin):
    """Publish exactly one workspace from a clean tree. Repeating it is harmless."""
    _require(os.geteuid() == 0)
    uid, gid = _account(service_account)
    config = _manifest_config(dict(issuer=issuer, subject=subject, workspace_id=workspace_id,
                                  operational_origin=operational_origin, entry_origin=entry_origin))
    directory = HOLDER_MANIFEST.parent
    _ensure_manifest_directory(directory)
    lock_path = directory / ".workspace-holder.lock"
    _ensure_lock(lock_path)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(lock_path, flags), "rb+") as lock:
        info = os.fstat(lock.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _provision(config, service_account, uid, gid)


def _provision(config, account, uid, gid):
    if os.path.lexists(HOLDER_MANIFEST):
        installed = _installed(*_read(HOLDER_MANIFEST), check_process=False)
        _require(installed.config == config and installed.service_account == account)
        return
    _trusted_directory(CONNECTOR_STATE.parent)
    _trusted_directory(_HOLDER_SOCKET.parent.parent)
    _require(not os.path.lexists(_HOLDER_SOCKET.parent))
    service = {"name": account, "uid": uid, "gid": gid}
    scope = asdict(config)
    pending = HOLDER_MANIFEST.with_name(".workspace-holder.pending")
    if not os.path.lexists(pending):
        try:
            CONNECTOR_STATE.mkdir(mode=0o700)
        except FileExistsError:
            # A crash before staging the manifest leaves an empty,
            # root-controlled directory with no member to adopt.
            _private_stat(CONNECTOR_STATE, 0, 0, stat.S_ISDIR, 0o700)
            _require(not os.path.ismount(CONNECTOR_STATE) and not any(CONNECTOR_STATE.iterdir()))
        _sync_directory(CONNECTOR_STATE.parent)
        _stage(pending, {"account": service, "scope": scope,
                         "state": list(_identity(CONNECTOR_STATE.lstat()))}, gid)
    value, info = _read(pending)
    if type(value) is not dict or value.get("account") != service or value.get("scope") != scope:
        raise ValueError("workspace holder provisioning is pending for another scope")
    state_info = CONNECTOR_STATE.lstat()
    _require(value == {"account": service, "scope": scope, "state": list(_identity(state_info))}
             and info.st_gid == gid and stat.S_ISDIR(state_info.st_mode)
             and stat.S_IMODE(state_info.st_mode) == 0o700
             and (state_info.st_uid, state_info.st_gid) in {(0, 0), (uid, gid)}
             and not any(CONNECTOR_STATE.iterdir()))
    os.chown(CONNECTOR_STATE, uid, gid)
    _sync_directory(CONNECTOR_STATE)
    os.replace(pending, HOLDER_MANIFEST)
    _sync_directory(HOLDER_MANIFEST.parent)


def installed_holder_unit_plan(executable):
    """Render the two existing services for the installed, reserved account."""
    _require(os.geteuid() == 0)
    executable = Path(executable)
    _require(bool(re.fullmatch(r"/[A-Za-z0-9_./-]{1,255}", str(executable)))
             and ".." not in executable.parts)
    _trusted_directory(executable.parent)
    info = executable.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
             and bool(info.st_mode & 0o001))
    holder = _installed(*_read(HOLDER_MANIFEST), check_process=False)
    units = unit_plan({"uid": holder.uid, "gid": holder.gid, "home": pwd.getpwnam(holder.service_account).pw_dir})
    units[f"{ENTRY}.service.d/10-managed-holder.conf"] = (
        f"[Unit]\nConditionPathExists=\nConditionPathExists={HOLDER_MANIFEST}\n"
        f"[Service]\nExecStart=\nExecStart={executable} host owner serve-workspace-read-entry "
        f"--config {HOLDER_MANIFEST} --socket {ENTRY_SOCKET}\n"
    ).encode("ascii")
    return units
