"""One locally approved first-team setup; the canonical Git operation owns all work.

The connected credential is identity evidence, not setup authority. Optional
setup storage is initialized only by explicit local approval. No HTTP read or
constructor repairs it. Same-UID file mutation remains outside this boundary.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from types import SimpleNamespace
from uuid import uuid4
import shlex

from .owner_access import AccessDenied, AccessUnavailable
from .owner_connected import OwnerConnected
from .owner_source import source_host_uid, fresh_owner_setup

PLAN_SECONDS = 600
#: The most a browser accepts as one setup answer; the website's transport must hold the same bound.
SETUP_ANSWER_BYTES=131072
#: What a unit keeps in the plan a person is shown. A unit's environment and admission are the
#: computer's own working data: most of a plan's bytes, and nothing a person reads. With them a real
#: first team's plan is larger than SETUP_ANSWER_BYTES, so no browser could ever show its Preview.
#: Launch never reads this answer: the computer launches its own rendered plan, by fingerprint.
SHOWN_UNIT=("bot","enroll","fleet","phase","platform","scope","service","sha256","source")

def shown_effects(effects):
    """A rendered plan's effects as a Preview answers them: each unit without its working data."""
    units=effects.get("units") if isinstance(effects,dict) else None
    if not isinstance(units,list): return effects
    return {**effects,"units":[{key:unit[key] for key in SHOWN_UNIT if key in unit} if isinstance(unit,dict) else unit
                               for unit in units]}

GRANT_SECONDS = 86400


def _linux():
    """The link marker's platform test: the computer run, and so the link, is Linux only for now."""
    return sys.platform.startswith("linux")


def preparing_seconds():
    """How long the context read keeps saying "preparing" when it cannot tell whether Preview runs.

    Only that case uses it: while the preview lease shows Preview alive the answer is "preparing"
    however long it takes, and once the lease shows it gone the answer is "failed" at once. Not a real
    limit: seven stage processes (authorize, retire-render, render, connectors, and after a download
    or a changed switch retire-render and render again, then prepare) each get git_update's stage
    timeout, plus 300 s for the Git and file steps between them, and a stage's deadline restarts
    whenever a unit or a connector copy finishes. Past it, an unreadable lease reads as "failed"."""
    from ..git_update import _STAGE_TIMEOUT
    return 7 * _STAGE_TIMEOUT + 300


_SCHEMA = (
    "CREATE TABLE setup_metadata(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)",
    "INSERT INTO setup_metadata VALUES(1,2)",
    # v2 keeps the existing reservation columns: launch_plan is the exact
    # configuration fingerprint, never a fabricated legacy plan identifier.
    "CREATE TABLE setup_grant(singleton INTEGER PRIMARY KEY CHECK(singleton=1),snapshot TEXT NOT NULL,active INTEGER NOT NULL,launch_id TEXT,launch_plan TEXT)",
    "CREATE TABLE setup_previews(plan_id TEXT PRIMARY KEY,generation TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL,payload TEXT NOT NULL)",
)

@dataclass(frozen=True)
class SetupGrant:
    binding_snapshot: str
    template: str
    fleet: str
    repository: str | None
    installation: str
    source_revision: str
    install_directory: str
    generation: str
    created_at: float
    expires_at: float
    project_directory: str | None = None
    account_directory: str | None = None
    managed_owner: dict | None = None
    provider_signin: dict | None = None
    # The messages mark: ``{"alias": "human:<name>"}``, the name chosen on the guided team card.
    messages: dict | None = None


@dataclass(frozen=True)
class RetainedSetupState:
    state: str
    grant: SetupGrant | None = None
    launch_id: str | None = None
    launch_plan: str | None = None
    effective_active: bool = False


def _snapshot(grant):
    value = asdict(grant)
    if grant.project_directory is None:
        value.pop("project_directory")  # Preserve existing repository snapshots exactly.
    if grant.account_directory is None:
        value.pop("account_directory")
    if grant.managed_owner is None:
        value.pop("managed_owner")
    if grant.provider_signin is None:
        value.pop("provider_signin")
    if grant.messages is None:
        value.pop("messages")
    return json.dumps(value,sort_keys=True,separators=(",", ":"))


def grant_fields(grant):
    """An approval as reported: every field, except ``messages`` when the card carried no mark,
    so an unmarked approval reads exactly as before the mark existed."""
    value = asdict(grant)
    if grant.messages is None:
        value.pop("messages")
    return value


def retained_fields(retained):
    """``RetainedSetupState`` as reported, its approval through ``grant_fields``."""
    value = asdict(retained)
    if retained.grant is not None:
        value["grant"] = grant_fields(retained.grant)
    return value


def messages_shape(value):
    """The only stored form of the mark: the name's form, not today's reserved list, so a name
    approved earlier still loads if the list grows."""
    from ..operation_context import sender_name_form
    return isinstance(value, dict) and set(value) == {"alias"} and sender_name_form(value["alias"])


def _uuid(value):
    return isinstance(value,str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",value) is not None


def _managed_owner_shape(value):
    fields = {"origin", "tailscale", "tailscale_socket", "socket", "workspace_issuer", "workspace_origin"}
    return (isinstance(value, dict) and set(value) == {"override", "sha256", "config"}
            and isinstance(value["override"], str) and isinstance(value["sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is not None
            and isinstance(value["config"], dict) and set(value["config"]) == fields
            and all(v is None or isinstance(v, str) for v in value["config"].values()))


def private_owner_override_parent(path):
    """No other UID may replace the approved private policy or its ancestors."""
    parent = path.parent
    for directory in (parent, *parent.parents):
        info = directory.lstat()
        trusted_sticky = bool(info.st_mode & stat.S_ISVTX) and info.st_uid == 0
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.getuid()}
                or info.st_mode & 0o022 and not trusted_sticky):
            raise AccessDenied("setup_owner_binding_changed")
    info = parent.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise AccessDenied("setup_owner_binding_changed")


def check_managed_owner(value, root, installation, *, current=True):
    """Bind local service consent; the browser cannot choose ingress or a file."""
    if value is None:
        return
    from ..config import HOST_OVERRIDE_ENV, host_override_path, load_host_jobs
    from .owner_service import service_command
    if not _managed_owner_shape(value):
        raise AccessDenied("setup_owner_binding_changed")
    path = Path(value["override"])
    default = Path.home()/".config/claudlobby/system.yaml"
    if (not os.environ.get(HOST_OVERRIDE_ENV) or path != host_override_path()
            or not path.is_absolute() or path.resolve() != path or path == default
            or path.is_relative_to(Path(installation)) or path.is_relative_to(Path(root)/"state")):
        raise AccessDenied("setup_owner_binding_changed")
    private_owner_override_parent(path)
    config = value["config"]
    service_command(Path(root), Path(installation)/"bin/claudlobby", config)
    if not current:
        return
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022 or info.st_size > 1048576
            or hashlib.sha256(path.read_bytes()).hexdigest() != value["sha256"]):
        raise AccessDenied("setup_owner_binding_changed")
    job = load_host_jobs()["plane-owner"]
    if (job.get("enroll") is not True or job.get("unit") != "service"
            or job.get("script") != "$CLAUDLOBBY_CLI"
            or any(job.get(key) != selected for key, selected in config.items())):
        raise AccessDenied("setup_owner_binding_changed")


def managed_setup(root, grant=None, *, current=True):
    from ..resources import get_resources
    package = get_resources()
    installation = package.installation
    if (installation is None or installation.data_root != root
            or not isinstance(package.source_revision, str)
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", package.source_revision)
            or grant is not None and (str(installation.directory) != grant.installation
                or current and package.source_revision != grant.source_revision)):
        raise AccessDenied("setup_source_changed")
    return package


def state_lease_path(root, name):
    """A lease file in ``state/``, as state/provider-signin is: the owner storage directory admits only its own files."""
    state = Path(root) / "state"
    if state.resolve() != state.absolute():
        raise AccessUnavailable("setup state directory is not a plain directory")
    return state / name


@contextmanager
def private_lease(path, busy=AccessUnavailable):
    """Held by one process for exactly as long as it runs a step (Preview, a team plan); ``busy()`` is
    raised when another holds it.

    An advisory flock on a private file that is never removed: the operating system releases it when
    the holder closes it or dies, so a crash leaves no marker that reads as running. flock belongs to
    the open file, so a second open in the same process sees it held too. A read's probe
    (``lease_held``) holds it only for an instant, so a starting step tries for a moment before
    calling it busy.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise AccessUnavailable("a setup lease is not a private regular file")
        for attempt in range(50):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except BlockingIOError:
                if attempt == 49: raise busy() from None
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)  # Closing releases the lock.


def lease_held(path):
    """True while a process holds the lease at ``path``, False when none does, None when it cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None  # Absent (nothing took it on this root yet) or unreadable: unknown, never "gone".
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        return False
    finally:
        os.close(fd)


def launch_unfinished(installation):
    """Whether a team preparation a Launch dispatched has not finished cleanly. Reads only.

    True while its update record is not ``done``, or is ``done`` with health errors (a failed Launch), and
    when the update record cannot be read; False with no record. The parts read's ``launch_unfinished`` and
    the starter team read's null rule (``SetupEngine._starter_shown``) both decide with this one function.
    """
    from ..git_update import UpdateError, read_update, team_preparation
    try:
        record = read_update(installation)
        return (record is not None and team_preparation(record) and record.get("job_dispatch") is not None
                and (record["phase"] != "done" or bool(record.get("health_errors"))))
    except FileNotFoundError:
        return False
    except (UpdateError, OSError, ValueError, KeyError, TypeError):
        return True


def setup_still_stands(access, conn, active, grant):
    """Whether a stored approval still stands, without its time window: ``None`` when it does.

    ``"revoked"`` when it was withdrawn; ``"stale_binding"`` when the workspace binding is gone,
    is no longer active for the current owner, or differs from the one the approval pinned.
    ``retained_state`` and the setup finish both decide with this one function. Reads only,
    inside the caller's transaction on the authority database.
    """
    workspace = access.workspace()
    workspace._schema(conn)
    binding = workspace._binding(conn)
    owner = access._grant(conn)
    if active == 0:
        return "revoked"
    if (binding is None or workspace._state(binding, owner) != "active"
            or OwnerConnected._snapshot(binding) != grant.binding_snapshot):
        return "stale_binding"
    return None


def _binding(grant, record):
    return {"generation": grant.generation, "request_id": record["request_id"],
            "config_fingerprint": record["config_fingerprint"], "source_revision": grant.source_revision}


def _continuation(root, grant):
    from ..installation import Installation
    cli = Installation(Path(grant.installation), root).cli
    return shlex.join([str(cli), "--root", str(root), "host", "update", "continue"])


class OwnerSetup:
    def __init__(self, access):
        self.access=access
        self.connected=access.connected()

    @staticmethod
    def _schema(conn):
        types=dict(conn.execute("SELECT name,type FROM sqlite_master WHERE name IN ('setup_metadata','setup_grant','setup_previews')"))
        if types!={name:"table" for name in ("setup_metadata","setup_grant","setup_previews")}: raise AccessUnavailable()
        rows=conn.execute("SELECT singleton,version FROM setup_metadata").fetchall()
        if len(rows)==1 and tuple(rows[0])==(1,1):
            raise AccessUnavailable("historical sealed setup requires local recovery; not a Git setup operation")
        if len(rows)!=1 or tuple(rows[0])!=(1,2): raise AccessUnavailable()
        conn.execute("SELECT singleton,snapshot,active,launch_id,launch_plan FROM setup_grant LIMIT 0")
        conn.execute("SELECT plan_id,generation,created_at,expires_at,payload FROM setup_previews LIMIT 0")

    def candidate(self, principal, *, template, fleet, repository, install_directory, project_directory=None, account_directory=None,
                  managed_owner=None, provider_signin=None):
        # Reuse the installed template's finite repository/fleet policy, with a
        # harmless validation goal; no authoring, registration or staging here.
        from ..commands.setup import _template_config, _account_directory
        if not isinstance(fleet,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*",fleet): raise AccessDenied("setup_denied")
        if account_directory is not None:
            account_directory = str(_account_directory(account_directory))
        _template_config(template,fleet,repository,"Validate selected project scope", project_directory=project_directory,
                         **({"account_directory":account_directory} if account_directory is not None else {}))
        package=managed_setup(self.access.root)
        check_managed_owner(managed_owner, self.access.root, package.installation.directory, current=False)
        if provider_signin is not None:
            from .provider_signin import check_scope
            check_scope(provider_signin,self.access.root)
            if provider_signin["account_directory"] != str(Path(account_directory or Path.home()/".claude")):
                raise AccessDenied("signin_profile_changed")
        directory=Path(install_directory)
        if template == "local-project":
            from ..commands.setup import _local_project
            _local_project(project_directory, forbidden=(self.access.root, package.installation.directory, directory))
        if (not directory.is_absolute() or directory.resolve()!=directory or not directory.is_dir()
                or directory.is_symlink()):
            raise AccessDenied("setup_denied")
        with self.access._connection() as conn:
            _,binding=self.connected._context(conn,principal)
            now=self.access._now()
            return SetupGrant(OwnerConnected._snapshot(binding),template,fleet,repository,str(package.installation.directory),package.source_revision,
                str(directory),str(uuid4()),now,now+GRANT_SECONDS,project_directory,account_directory,managed_owner,provider_signin)

    def allow(self, expected, *, expected_retained=None):
        if type(expected) is not SetupGrant: raise AccessDenied("setup_denied")
        if expected.messages is not None and not messages_shape(expected.messages): raise AccessDenied("setup_denied")
        check_managed_owner(expected.managed_owner, self.access.root, expected.installation)
        with self.access._connection(write=True) as conn:
            binding=self.access.workspace()._active_binding(conn,self.access._grant(conn).principal)
            if OwnerConnected._snapshot(binding)!=expected.binding_snapshot: raise AccessDenied("setup_denied")
            if not expected.created_at<=self.access._now()<expected.expires_at: raise AccessDenied("setup_denied")
            names={row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            if not names & {"setup_metadata","setup_grant","setup_previews"}:
                for statement in _SCHEMA: conn.execute(statement)
            self._schema(conn)
            if expected_retained is not None and self._retained_state(conn) != expected_retained:
                raise AccessDenied("setup_state_changed")
            row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
            if row:
                retained=self._grant(row)
                if (row["active"] == 1 and retained.binding_snapshot==OwnerConnected._snapshot(binding)
                        and retained.created_at<=self.access._now()<retained.expires_at):
                    raise AccessDenied("setup_already_allowed")
                if row["launch_id"] is not None or conn.execute("SELECT 1 FROM setup_previews LIMIT 1").fetchone():
                    raise AccessDenied("setup_original_request_retained")
            conn.execute("INSERT OR REPLACE INTO setup_grant VALUES(1,?,1,NULL,NULL)",(_snapshot(expected),))
            if expected.provider_signin is not None:
                from .provider_signin import ProviderSignin
                ProviderSignin.initialize(conn)

    def retained_state(self):
        """Local observation including withdrawn/expired grants and original launch IDs."""
        with self.access._connection() as conn:
            return self._retained_state(conn)

    def _retained_state(self, conn):
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        if not names & {"setup_metadata", "setup_grant", "setup_previews"}:
            return RetainedSetupState("absent")
        versions=conn.execute("SELECT singleton,version FROM setup_metadata").fetchall() if "setup_metadata" in names else []
        if len(versions)==1 and tuple(versions[0])==(1,1):
            row=conn.execute("SELECT launch_id,launch_plan FROM setup_grant WHERE singleton=1").fetchone()
            return RetainedSetupState("legacy_recovery_required", launch_id=row[0] if row else None,
                                      launch_plan=row[1] if row else None)
        self._schema(conn)
        row = conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
        if row is None:
            return RetainedSetupState("absent")
        if row["active"] not in (0, 1) or ((row["launch_id"] is None) != (row["launch_plan"] is None)):
            raise AccessUnavailable()
        if row["launch_id"] is not None and (not _uuid(row["launch_id"])
                or not isinstance(row["launch_plan"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["launch_plan"])):
            raise AccessUnavailable()
        grant = self._grant(row)
        now = self.access._now()
        standing = setup_still_stands(self.access, conn, row["active"], grant)
        state = ("revoked" if standing == "revoked" else "expired" if now >= grant.expires_at
                 else "not_yet_valid" if now < grant.created_at
                 else standing or "allowed")
        return RetainedSetupState(state, grant, row["launch_id"], row["launch_plan"], state == "allowed")

    def local(self):
        with self.access._connection() as conn:
            names={row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            if not names & {"setup_metadata","setup_grant","setup_previews"}:
                return None
            self._schema(conn)
            row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
            return self._grant(row) if row and row["active"]==1 else None

    @staticmethod
    def _grant(row):
        value=json.loads(row["snapshot"])
        base={"binding_snapshot","template","fleet","repository","installation","source_revision",
              "install_directory","generation","created_at","expires_at"}
        if not isinstance(value,dict): raise AccessUnavailable()
        fields = set(value) - {"managed_owner","provider_signin","messages"}
        if "messages" in value and not messages_shape(value["messages"]): raise AccessUnavailable()
        if "provider_signin" in value:
            from .provider_signin import scope_shape
            if not scope_shape(value["provider_signin"]): raise AccessUnavailable()
        if "managed_owner" in value and not _managed_owner_shape(value["managed_owner"]): raise AccessUnavailable()
        if value.get("template") == "revenue-web-app":
            if fields!=base or not isinstance(value.get("repository"),str): raise AccessUnavailable()
        elif value.get("template") == "local-project":
            if (fields not in (base|{"project_directory"},base|{"project_directory","account_directory"})
                    or value.get("repository") is not None or not isinstance(value.get("project_directory"),str)
                    or "account_directory" in value and not isinstance(value["account_directory"],str)): raise AccessUnavailable()
        else: raise AccessUnavailable()
        grant=SetupGrant(**value)
        if (not _uuid(grant.generation) or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in (grant.created_at,grant.expires_at))
                or grant.expires_at-grant.created_at!=GRANT_SECONDS): raise AccessUnavailable()
        return grant

    def revoke(self, expected):
        with self.access._connection(write=True) as conn:
            self._schema(conn)
            # Local withdrawal uses current owner authority, not a still-active
            # workspace. Exact retained grant equality prevents replacement races.
            self.access._grant(conn)
            row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
            if not row or row["active"]!=1 or self._grant(row)!=expected: raise AccessDenied("setup_denied")
            conn.execute("UPDATE setup_grant SET active=0 WHERE singleton=1")

    def _admit(self, conn, reader, *, expected=None, effects=False):
        host=source_host_uid(self.access.root)
        admission=self.connected._admit(conn,reader.token,reader.principal,host,
            self.access.workspace()._active_binding(conn,reader.principal).operational_origin)
        self._schema(conn)
        row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
        if not row or row["active"]!=1: raise AccessDenied("setup_not_allowed")
        grant=self._grant(row)
        if (grant.binding_snapshot!=OwnerConnected._snapshot(admission.binding)
                or not grant.created_at<=self.access._now()<grant.expires_at or expected is not None and grant!=expected
                or effects and row["launch_id"] is not None): raise AccessDenied("setup_denied")
        return grant,row

    def recovery_host(self, principal):
        """Setup-only identity recovery bound to this approval's original operation."""
        with self.access._connection() as conn:
            self._schema(conn)
            binding=self.access.workspace()._active_binding(conn,principal)
            row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
            if not row or row["active"]!=1: raise AccessDenied("setup_denied")
            grant=self._grant(row)
            if (grant.binding_snapshot!=OwnerConnected._snapshot(binding)
                    or not grant.created_at<=self.access._now()<grant.expires_at): raise AccessDenied("setup_denied")
            if self._request(conn,grant) is None: raise AccessDenied("setup_request_unknown")
            return binding.owner.host_uid

    def authorize(self, reader, *, expected=None, effects=False):
        with self.access._connection() as conn:
            return self._admit(conn,reader,expected=expected,effects=effects)[0]

    def session(self, reader):
        """The connected session alone, with no setup approval: the parts read's whole admission."""
        with self.access._connection() as conn:
            return self.connected._admit(conn,reader.token,reader.principal,source_host_uid(self.access.root),
                self.access.workspace()._active_binding(conn,reader.principal).operational_origin)

    @property
    def _lease_path(self):
        return state_lease_path(self.access.root, "setup-preview.lock")

    def preview_lease(self):
        """Held, by whichever process runs Preview, for exactly as long as it runs (``private_lease``)."""
        return private_lease(self._lease_path)

    def preview_running(self):
        """True while a process holds the preview lease, False when none does, None when it cannot be read."""
        try:
            path = self._lease_path
        except AccessUnavailable:
            return None
        return lease_held(path)

    def _scope(self, grant):
        return {"directory":grant.install_directory,
                "manifests":[str(self.access.root/"local"/grant.fleet/"fleet.yaml")]}

    def _preparing(self, grant, record):
        """This approval's own first-team operation, still in Preview's prepare phase.

        The same scope, target and request identity operation() requires; only the fields the prepare
        stages have not written yet may be missing: the configuration fingerprint (bound when
        preparation finalizes) and initialize (written just after it). Never an authority to launch.
        """
        finalized=record.get("finalized",True)
        fingerprint=record.get("config_fingerprint")
        return (record.get("initialization_scope")==self._scope(grant) and record.get("target")==grant.source_revision
                and _uuid(record.get("request_id")) and record.get("phase")=="prepare"
                and record.get("initialize",True) is True
                and (finalized is False and fingerprint is None
                     or finalized is True and isinstance(fingerprint,str) and re.fullmatch(r"[0-9a-f]{64}",fingerprint) is not None))

    def operation(self, grant):
        from ..git_update import read_update
        package=managed_setup(self.access.root,grant,current=False)
        record=read_update(package.installation)
        if record is None: return None
        scope=self._scope(grant)
        if (record.get("initialization_scope")!=scope or record.get("target")!=grant.source_revision
                or not record.get("initialize") or not _uuid(record.get("request_id"))
                or not isinstance(record.get("config_fingerprint"),str)
                or not re.fullmatch(r"[0-9a-f]{64}",record["config_fingerprint"])):
            raise AccessDenied("setup_original_operation_changed")
        return record

    def kept_preview(self, retained, record):
        """True only when ``record`` is this approval's own prepared Preview and nothing was launched.

        The guide may start again over it (the page that embedded the last run closed it before
        Launch). The approval is active and holds no launch; the record is the one operation()
        accepts for it, finalized at quiesce with no stage error, its configuration not committed and
        never dispatched (nothing a continue saves first: quiet or notice support, job support or dispatch); and the Preview row kept for this approval names exactly that record, as
        retain() binds it, whether or not its window has passed. Anything else is not a Preview.
        """
        if (retained is None or retained.state != "allowed" or not retained.effective_active
                or retained.grant is None or retained.launch_id is not None or retained.launch_plan is not None):
            return False
        grant = retained.grant
        try:
            if self.operation(grant) != record:
                return False
            with self.access._connection() as conn:
                if self._retained_state(conn) != retained:
                    return False
                row = conn.execute("SELECT payload FROM setup_previews WHERE generation=?", (grant.generation,)).fetchone()
                kept = json.loads(row["payload"]).get("request") if row is not None else None
        except (AccessDenied, AccessUnavailable, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        return (kept is not None and kept == _binding(grant, record)
                and record.get("phase") == "quiesce" and record.get("finalized", True) is True
                and not record.get("stage_error") and not record.get("config_committed")
                and all(record.get(key) is None for key in ("quiet_support", "notice_support", "job_dispatch", "updater_job", "job_support")))

    def _request(self, conn, grant):
        row=conn.execute("SELECT payload FROM setup_previews WHERE generation=?",(grant.generation,)).fetchone()
        if row is None: return None
        payload=json.loads(row["payload"])
        request=payload.get("request")
        record=self.operation(grant)
        if record is None:
            if request is not None: return request  # Missing original operation never authorizes a retry.
            raise AccessUnavailable("setup preview outcome unknown; inspect host update status locally")
        actual=_binding(grant,record)
        if request is not None:
            if request!=actual: raise AccessDenied("setup_original_operation_changed")
        else:
            # Recover a lost preview response from the canonical frozen bytes,
            # not from mutable authoring or a replacement operation.
            self.check_frozen(grant,record,payload["goal"])
        return actual

    def check_frozen(self, grant, record, goal):
        """The operation's frozen configuration is exactly this approval's first team with ``goal``.

        Read from the canonical frozen bytes of ``record``'s configuration fingerprint, never from the
        team's own files. Refuses (AccessDenied) otherwise; returns nothing.
        """
        from ..config_plan import read_rendered
        from ..commands.setup import _template_config
        rendered=read_rendered(self.access.root,record["config_fingerprint"])
        if grant.managed_owner is not None:
            frozen = rendered.inputs.get(grant.managed_owner["override"], {}).get("state", {})
            if (frozen.get("resolved") != grant.managed_owner["override"]
                    or frozen.get("node", {}).get("kind") != "file"
                    or frozen["node"].get("sha256") != grant.managed_owner["sha256"]):
                raise AccessDenied("setup_owner_binding_changed")
        if rendered.revision!=grant.source_revision or rendered.fleets!=(grant.fleet,):
            raise AccessDenied("setup_other_fleet")
        sources=rendered.effects.get("fleet_sources")
        if not isinstance(sources,dict) or set(sources)!={grant.fleet}:
            raise AccessDenied("setup_original_operation_changed")
        item=sources[grant.fleet]
        if not isinstance(item,dict) or set(item)!={"fleet","projects"}:
            raise AccessDenied("setup_original_operation_changed")
        manifest,content=rendered.frozen_input(item["fleet"],required=True)
        projects,project_content=rendered.frozen_input(item["projects"])
        expected=self.access.root/"local"/grant.fleet/"fleet.yaml"
        if (manifest!=expected or projects!=expected.parent/"projects.yaml" or project_content is not None
                or rendered.effects.get("fleet_manifests",{}).get(grant.fleet)!=str(expected)):
            raise AccessDenied("setup_original_operation_changed")
        if content!=_template_config(grant.template,grant.fleet,grant.repository,goal,
                **({"project_directory": grant.project_directory} if grant.project_directory is not None else {}),
                **({"account_directory": grant.account_directory} if grant.account_directory is not None else {})):
            raise AccessDenied("setup_original_operation_changed")

    def preview_status(self, reader):
        """What became of this approval's Preview, for the context read only: (state, request, reserved, kept).

        state is "none" (no preview row), "preparing" (a row without a kept request whose update record
        is absent or is this approval's own operation still in its prepare phase; "failed" instead when
        that record carries a stage error), or None, when the original request rules (_request) decide
        exactly as before, refusals included. kept is the row's goal and window, with the record read.
        """
        with self.access._connection() as conn:
            grant,row=self._admit(conn,reader)
            reserved=row["launch_id"] is not None
            preview=conn.execute("SELECT created_at,expires_at,payload FROM setup_previews WHERE generation=?",(grant.generation,)).fetchone()
            if preview is None: return "none",None,reserved,None
            payload=json.loads(preview["payload"])
            kept={"goal":payload["goal"],"created_at":preview["created_at"],"expires_at":preview["expires_at"],"record":None}
            if payload.get("request") is None and not reserved:
                from ..git_update import read_update
                record=read_update(managed_setup(self.access.root,grant,current=False).installation)
                if record is None or self._preparing(grant,record):
                    return ("failed" if record is not None and record.get("stage_error") else "preparing"),None,reserved,{**kept,"record":record}
            return None,self._request(conn,grant),reserved,kept

    def retained_request(self, reader):
        with self.access._connection() as conn:
            grant,row=self._admit(conn,reader)
            return self._request(conn,grant),row["launch_id"] is not None

    def begin_preview(self, reader, grant, goal):
        with self.access._connection(write=True) as conn:
            self._admit(conn,reader,expected=grant,effects=True)
            if conn.execute("SELECT 1 FROM setup_previews LIMIT 1").fetchone():
                raise AccessDenied("setup_original_request_retained")
            now=self.access._now()
            conn.execute("INSERT INTO setup_previews VALUES(?,?,?,?,?)",(grant.generation,grant.generation,now,
                min(now+PLAN_SECONDS,grant.expires_at),json.dumps({"goal":goal,"request":None})))

    def retain(self, reader, grant, record):
        with self.access._connection(write=True) as conn:
            self._admit(conn,reader,expected=grant,effects=True)
            request=self._request(conn,grant)
            if request!=_binding(grant,record): raise AccessDenied("setup_original_operation_changed")
            row=conn.execute("SELECT payload,expires_at FROM setup_previews WHERE generation=?",(grant.generation,)).fetchone()
            payload=json.loads(row["payload"])
            payload["request"]=request
            conn.execute("UPDATE setup_previews SET payload=? WHERE generation=?",(json.dumps(payload),grant.generation))
            return request,row["expires_at"]

    def reserve(self, reader, grant, request):
        with self.access._connection(write=True) as conn:
            _,row=self._admit(conn,reader,expected=grant)
            if self._request(conn,grant)!=request: raise AccessDenied("setup_request_unknown")
            if row["launch_id"] is not None:
                if (row["launch_id"],row["launch_plan"])!=(request["request_id"],request["config_fingerprint"]):
                    raise AccessDenied("setup_consumed")
                return False
            preview=conn.execute("SELECT created_at,expires_at FROM setup_previews WHERE generation=?",(grant.generation,)).fetchone()
            if not preview[0]<=self.access._now()<preview[1]: raise AccessDenied("setup_preview_expired")
            conn.execute("UPDATE setup_grant SET launch_id=?,launch_plan=? WHERE singleton=1",
                         (request["request_id"],request["config_fingerprint"]))
            return True

    def request(self, reader, grant, request):
        with self.access._connection() as conn:
            self._admit(conn,reader,expected=grant)
            if self._request(conn,grant)!=request: raise AccessDenied("setup_request_unknown")


class SetupEngine:
    # live: sampler.team_live over this process's live poll, for team_state; None where there is none.
    def __init__(self, access, live=None):
        self.live=live
        self.store=OwnerSetup(access)
        self.root=access.root
        from threading import Lock
        self._effects_lock=Lock()
        from .provider_signin import ProviderSignin
        self.signin=ProviderSignin(self.store)

    def _first_team(self,grant):
        from ..context import declared_paths
        from ..resources import get_resources
        from ..paths import _iter_fleet_dirs
        fresh_owner_setup(self.root)
        target=self.root / "local" / grant.fleet
        if (self.root / "local").is_symlink(): raise AccessDenied("setup_other_fleet")
        if (self.root / "local").exists():
            if any(path!=target or path.is_symlink() for path in (self.root / "local").iterdir()): raise AccessDenied("setup_other_fleet")
        if target.exists() and any(path.name!="fleet.yaml" for path in target.iterdir()):
            raise AccessDenied("setup_other_inputs")
        declarations=declared_paths(self.root,get_resources())
        if any(paths.fleet_dir!=target for paths in declarations): raise AccessDenied("setup_other_fleet")
        for directory in _iter_fleet_dirs(self.root / "local"):
            runtime=directory / "runtime"
            if runtime.is_symlink() or runtime.exists() and (not runtime.is_dir() or next(runtime.iterdir(),None) is not None):
                raise AccessDenied("setup_existing_runtime")

    def _plan(self,grant,request,expires_at,phase):
        from ..config_plan import read_rendered
        from ..commands.host_owner_setup import computer_can_finish
        rendered=read_rendered(self.root,request["config_fingerprint"])
        return {"version":3 if grant.template == "local-project" else 2,**request,"expires_at":expires_at,
            "fleets":list(rendered.fleets),"changes":[asdict(change) for change in rendered.changes],
            "effects":shown_effects(rendered.effects),"dispatch":"prepared","phase":phase,
            # A marked approval: Launch sends this Preview's goal to the lead once. The computer finishes it
            # where its own starter can (the guide's start asks the same check), else the page.
            **({"sends_goal":True,"finish":"computer" if computer_can_finish(self.root) else "page"}
               if grant.messages is not None else {})}

    def _retained_plan(self,grant,request,kept):
        """The prepared first team a Preview kept, shaped as its response, for a page whose response was lost."""
        try:
            record=self.store.operation(grant)
            if record is None or record["phase"]!="quiesce": return None
            return {**self._plan(grant,request,kept["expires_at"],record["phase"]),"goal":kept["goal"]}
        except (AccessDenied,AccessUnavailable,OSError,ValueError,KeyError): return None

    def _preview_state(self,grant,request,reserved,state,kept,running):
        """preview_state for the context read (none, preparing, ready, expired, failed), or None beside a
        reserved launch or a kept request the computer cannot show as a plan; and the plan when ready.
        running is the preview lease's answer, read after the status (see context)."""
        now=self.store.access._now()
        if state=="preparing":
            if running is False or running is None and now>=kept["created_at"]+preparing_seconds():
                return "failed",None
            return state,None
        if state is not None or reserved: return state,None
        try: record=self.store.operation(grant)
        except (AccessDenied,AccessUnavailable,OSError,ValueError,KeyError): record=None
        # Only a prepared, unlaunched operation is a preview; one a local continue moved on is read as before.
        if record is None or record["phase"]!="quiesce": return None,None
        if not now<kept["expires_at"]: return "expired",None
        preview=self._retained_plan(grant,request,kept)
        return ("ready",preview) if preview is not None else (None,None)

    def context(self,reader):
        grant=self.store.authorize(reader)
        managed_setup(self.root,grant,current=False)
        state,request,reserved,kept=self.store.preview_status(reader)
        running=None
        if state=="preparing":
            # The lease works across processes: each SSH call is its own process, the listener one for many.
            running=self.store.preview_running()
            if running is False:
                # A Preview may have finished between that read and this test. Its request is filled only while it
                # holds the lease, and no second row can begin, so a second read is final.
                state,request,reserved,kept=self.store.preview_status(reader)
        state,preview=self._preview_state(grant,request,reserved,state,kept,running)
        recorded=state=="failed" and kept["record"] is not None  # a failed preparation the computer can continue
        return {"version":3 if grant.template == "local-project" else 2,"template":grant.template,"fleet":grant.fleet,
            **({"project_directory":grant.project_directory} if grant.template == "local-project" else {"repository":grant.repository}),
            "source_revision":grant.source_revision,"generation":grant.generation,"expires_at":grant.expires_at,
            **({"managed_owner":True} if grant.managed_owner is not None else {}),
            **({"sends_goal":True} if grant.messages is not None else {}),
            **({"provider_signin":True,"signin_attempt":self.signin.summary(reader,grant) if request is None else None} if grant.provider_signin is not None else {}),
            "request":request,"launch_reserved":reserved,
            **({"preview_state":state} if state is not None else {}),
            **({"preview":preview} if preview is not None else {}),
            **({"continuation":_continuation(self.root,grant)} if request and not reserved or recorded else {})}

    def state(self,reader):
        """The parts read: what this computer has, for the workspace's parts view. Reads only; writes nothing.

        Admitted by a connected session alone (the HTTP door checks it before and after). ``computer`` is
        ``started`` for a computer started with no team (phase 1's ``start_state``) or one whose committed
        configuration lists a team; ``teams`` counts the committed configuration's teams, 0 where there is
        none yet and None where it cannot be read; ``not_started`` beside that None means "can't tell".
        ``provider`` is ``linked`` exactly when a Claude sign-in line is saved on this computer, by the check every sign-in
        attempt already makes (the line's value is never read out); no approval and no attempt's record
        decides it. It is ``unknown`` when the file is there and cannot be read (``saved_signin``),
        and ``signed_out``, with ``signed_out_since``, when Claude refused a bot that uses it (``computer_signed_out``). ``teams`` is a
        count, not a running state: it is also true mid-Launch, after a failed Launch and after a stop.
        ``provider.link`` is ``available`` on a started Linux computer (phase 1's ``start_state``) with no team
        approval or Launch retained, where Claude is linked with a link approval; ``not_here`` on every other
        computer (a nine-card one, an unstarted one, a Mac). It is the same for a computer whatever its approvals.
        ``provider.can_replace`` is true while a link run asked to replace the saved sign-in passes the quick checks
        (``replacement_ready``), and left out otherwise. ``provider.signin`` is present only while the computer holds a link approval that has not lapsed unused
        and Claude is not linked, or that approval replaces the saved sign-in (``_link_signin_part``); a
        computer with no link approval never has it.
        ``team.state`` is ``launch_unfinished`` while a team preparation that a Launch dispatched has not
        finished cleanly (its update record is not ``done``, or is ``done`` with health errors), or when the
        update record cannot be read; ``approved`` when it is not that, the retained team approval is valid
        now (``allowed``: not withdrawn, expired, not yet valid or bound to a changed setup), and the committed
        configuration was read and does not list that approval's team (nothing it set up runs; a ``teams`` of
        0 alone, which an absent configuration also gives, never says so); otherwise ``none``.
        So a computer with no committed configuration yet reads ``none`` even with an approval. ``team.start``
        is ``team_state``'s answer, with liveness from this process's live poll, or ``unknown`` when that
        cannot be read. ``team.choices`` is the highest form of a person's own team this version can start
        (``team_choices.py``); an older one leaves it out. Later versions add keys and states inside a part; ``version`` stays 1 while nothing is removed.
        """
        from ..active_config import config_absent, read_current_config
        from ..config_plan import PlanError
        from ..team_choices import FORM
        from .owner_source import STARTED, start_state
        from .provider_signin import _TEAM_TABLES, _names, replacement_ready, saved_signin, team_retained
        from .team_start import team_state
        from .sampler import discover_bot_dirs
        from ..claude_signin import computer_signed_out
        self.store.session(reader)
        package=managed_setup(self.root)
        installation=package.installation
        try: fleets=read_current_config(self.root,installation=installation)["fleets"]; teams=len(fleets)
        except (PlanError,OSError,ValueError,KeyError,TypeError):  # says nothing of a team
            fleets=None; teams=0 if config_absent(self.root) else None
        here=start_state(self.root,installation) in STARTED
        started=here or bool(teams)
        link="not_here"
        if here and _linux():
            try:
                with self.store.access._connection() as conn:
                    if not team_retained(self.store.access,conn): link="available"
            except (AccessDenied,AccessUnavailable): pass  # a team setup that cannot be read is not this road
        provider=saved_signin(self.root)
        linked=provider=="linked"
        signin=self._link_signin_part(replacing=linked)  # linked wins, except over an approval to replace it
        try: refused=computer_signed_out(self.root,[path for _,_,path in discover_bot_dirs(self.root)]) if linked else None
        except OSError: refused=None  # a bot's folder that cannot be listed says nothing of the sign-in
        can_replace=link=="available" and replacement_ready(self.root,installation)
        unfinished=launch_unfinished(installation)  # an unreadable record counts: the guide's own view stays
        approved=False
        if not unfinished and fleets is not None:
            try:
                with self.store.access._connection() as conn:
                    if _names(conn)&_TEAM_TABLES:
                        retained=self.store._retained_state(conn)
                        approved=(retained.grant is not None and retained.state=="allowed"
                                  and retained.grant.fleet not in fleets)
            except (AccessDenied,AccessUnavailable): pass  # a team setup that cannot be read says nothing
        team="launch_unfinished" if unfinished else "approved" if approved else "none"
        try: start=team_state(self.store.access,installation,live=self.live)
        except (AccessDenied,AccessUnavailable,OSError,ValueError,KeyError,TypeError): start={"state":"unknown"}
        return {"version":1,"revision":package.source_revision,"computer":"started" if started else "not_started",
            "provider":{**({"state":provider} if refused is None else {"state":"signed_out","signed_out_since":refused["since"]}),"link":link,**({"can_replace":True} if can_replace else {}),**({"signin":signin} if signin is not None else {})},
            "team":{"state":team,"start":start,"choices":FORM,"requests_waiting":self._requests_waiting(package),
                    "projects_change":self._projects_change(package)},
            "teams":teams,"bots":[],"helper":{"state":"later" if linked else "asleep"}}

    def _projects_change(self,package):
        """``team.projects_change``: where the team projects edit in the update record stands, as
        ``{"state","request_id"}`` (``changing``, ``done``, ``failed`` or ``refused``), None when there is no
        such edit, or the state ``unknown`` with no request id when the record cannot be read."""
        from .projects_read import RecordUnread, change_record
        try: found=change_record(package.installation,self.root)
        except RecordUnread: return {"state":"unknown","request_id":None}
        return None if found is None else {"state":found[1],"request_id":found[2]}

    def _requests_waiting(self,package):
        """``team.requests_waiting``: the team requests waiting for an answer, up to 99, or None (``waiting_count``)."""
        from .team_answer import waiting_count
        return waiting_count(self.store.access,package)

    def requests(self,reader):
        """The requests read: what the teams on this computer wait to be answered. Reads only.

        Admitted by a connected session alone, like ``state``. At most 20 rows, newest first, each with its
        permission id, team, kind, who asked, the task's title (the bot's own words), when, and whether this
        computer can show it on a card. No scope, reason or review text: only a card carries those. ``unread``
        names the teams it could not read in full.
        """
        from .team_answer import waiting
        self.store.session(reader)
        return waiting(self.store.access,managed_setup(self.root))

    def projects(self,reader):
        """The projects read: each team's projects, each bot's copy, and the repositories on this computer.

        Reads only; admitted by a connected session alone, like ``requests``. The shape, the caps and the
        time budget are in ``projects_read``.
        """
        from .projects_read import read_projects
        self.store.session(reader)
        return read_projects(self.root,managed_setup(self.root))

    def _starter_shown(self, installation):
        """Whether the workspace may show the starter team: nothing configured, launching or launched. Reads only.

        False when the committed configuration lists a team, or exists and cannot be read (an absent one is
        the fresh state, which shows it); when a team preparation a Launch dispatched has not finished cleanly
        (``launch_unfinished``, which ``state`` also reads: not done, or done with health errors, which is also
        a failed Launch), or the update record cannot be read; and when the team setup's tables hold a Launch
        reservation or a prepared request (``context``'s ``launch_reserved`` and ``request``), or cannot be
        read. ``approved`` alone, the normal guided state before Preview, still shows it.

        Anything it cannot read hides the team on purpose (fails closed): a starter team drawn over a Launch
        this cannot see would describe a team that may not be the one running.
        """
        from ..active_config import config_absent, read_current_config
        from ..config_plan import PlanError
        from .provider_signin import _TEAM_TABLES, _names
        try:
            if read_current_config(self.root,installation=installation)["fleets"]: return False
        except (PlanError,OSError,ValueError,KeyError,TypeError):
            if not config_absent(self.root): return False
        if launch_unfinished(installation): return False
        try:
            with self.store.access._connection() as conn:
                if _names(conn)&_TEAM_TABLES:
                    if self.store._retained_state(conn).launch_id is not None: return False
                    for row in conn.execute("SELECT payload FROM setup_previews"):
                        if json.loads(row["payload"]).get("request") is not None: return False
        except (AccessDenied,AccessUnavailable,ValueError,TypeError,KeyError,AttributeError): return False
        return True

    def team(self,reader):
        """The starter team read: the team the website will start, before Claude and before Launch. Reads only.

        Admitted by a connected session alone, like ``state``. ``team`` is null whenever anything is configured,
        launching or launched (``_starter_shown``); otherwise it describes the first team (plane/starter_team.py) over
        the new project a start would name now (``team_start.free_project_name``), composed in memory:
        nothing is written. ``revision`` names the installed source and the composed configuration, so a view can tell
        whether instructions it already holds are still current.
        """
        from .starter_team import starter_team
        from .team_start import free_project_name
        self.store.session(reader)
        package=managed_setup(self.root)
        if not self._starter_shown(package.installation): return {"version":1,"team":None}
        return {"version":1,"team":starter_team(self.root,package,free_project_name())}

    def instructions(self,reader,bot):
        """One starter bot's full instructions (its composed CLAUDE.md), as this computer would compose them today.

        Admitted by a connected session alone, like ``team``, and refused wherever ``team`` is null or the bot is
        not a starter member. Composes in memory, one at a time, and writes nothing. An answer whose serialized
        body would pass ``starter_team.INSTRUCTIONS_MAX`` says ``too_long`` instead of carrying the text.
        """
        from .starter_team import StarterRefused, starter_instructions
        from .team_start import free_project_name
        self.store.session(reader)
        package=managed_setup(self.root)
        if not self._starter_shown(package.installation): raise AccessDenied("starter_team_absent")
        try: return starter_instructions(self.root,package,bot,free_project_name())
        except StarterRefused as refused: raise AccessDenied(refused.code) from None

    def _link_signin_part(self,*,replacing=False):
        """The parts read's ``provider.signin``: the link approval's sign-in, which a view resumes from alone.

        None with no link approval, one that lapsed unused (no attempt has its generation and its
        ``unused_until`` has passed), one whose whole allowance (``expires_at``) has passed with no attempt
        running, one made under another connection than this computer's active one, or one that cannot be read:
        the view then offers Link Claude again. One for a run's own sign-in is None too: the run is its only
        view. ``replacing`` leaves out every
        approval but one that replaces the saved sign-in. Otherwise ``generation`` and ``phase``:
        ``approved`` before its first attempt, ``waiting`` while its current attempt runs (a starting or
        waiting row with the sign-in lease held), else ``ended``. Then that attempt's ``attempt_id``,
        ``state`` and ``reason`` (null before one; a starting or waiting row whose lease is free reads
        ``unknown``/``interrupted``, as status reads it), ``code_sent``, ``retryable`` (begin would admit a
        new attempt ID under this approval) and ``unconfirmed`` (an ``unknown``/``child_quiet_unproven``
        attempt whose lease is still held). Never a url, code or token: the url stays in status.
        """
        from .provider_signin import LinkStore, ProviderSignin, _TERMINAL, _names, signin_running
        try:
            with self.store.access._connection() as conn:
                approval=LinkStore._read(conn)
                if approval is None or approval.over_run or replacing and not approval.replaces: return None
                if approval.binding_snapshot!=self.store.connected.standing(conn)[1]: return None  # another connection's
                rows=0
                current=None
                if "setup_provider" in _names(conn):
                    rows=ProviderSignin._attempts(conn,approval,None)
                    current,_=ProviderSignin._current(conn)
            part={"generation":approval.generation,"phase":"approved","attempt_id":None,"state":None,"reason":None,
                  "code_sent":False,"retryable":False,"unconfirmed":False}
            now=self.store.access._now()
            if not rows:
                return None if now>=approval.unused_until else part
            # Past the whole allowance nothing more can begin under it: an ended attempt's line gives way to Link
            # Claude, on purpose, since its Try again or Check again could only be refused.
            if now>=approval.expires_at and not signin_running(self.root): return None
            part["phase"]="ended"
            if current is None or current["generation"]!=approval.generation: return part
            held=signin_running(self.root)
            state,reason=current["state"],current["reason"]
            if state not in _TERMINAL:
                if held: part["phase"]="waiting"
                else: state,reason="unknown","interrupted"
            return {**part,"attempt_id":current["attempt_id"],"state":state,"reason":reason,"code_sent":current["code_delivered"]==1,
                "retryable":part["phase"]=="ended" and not held and ProviderSignin._retryable(current,rows) and self.signin._room(approval),
                "unconfirmed":(state,reason)==("unknown","child_quiet_unproven") and held}
        except (AccessDenied,AccessUnavailable): return None  # the view offers Link Claude again; a new yes replaces the row

    def signin_link_held(self):
        """Does this computer hold a link approval? Without one, a sign-in call is today's team call, in today's order."""
        from .provider_signin import LinkStore
        with self.store.access._connection() as conn:
            return LinkStore._read(conn) is not None

    def _team_signin(self,generation):
        """Does a sign-in call naming ``generation`` go to the team approval? Otherwise to the link approval.

        A computer that holds no link approval: the team approval, so every computer without one keeps
        exactly today's calls and answers. With one: none of the three team tables, the link approval;
        some but not all, AccessUnavailable, as every team read; all three, the team approval when it is
        active and names this generation, else the link approval.
        """
        from .provider_signin import LinkStore, _TEAM_TABLES, _names
        with self.store.access._connection() as conn:
            if LinkStore._read(conn) is None: return True
            present=_names(conn)&_TEAM_TABLES
            if not present: return False
            if present!=_TEAM_TABLES: raise AccessUnavailable()
            self.store._schema(conn)
            row=conn.execute("SELECT * FROM setup_grant WHERE singleton=1").fetchone()
            return row is not None and row["active"]==1 and self.store._grant(row).generation==generation

    def signin_approval(self,reader,generation):
        """The approval a sign-in call names, team or link, admitted; the HTTP door closes with it."""
        if self._team_signin(generation):
            grant=self.store.authorize(reader)
        else:
            grant=self.signin.link.authorize(reader)
        if grant.generation!=generation: raise AccessDenied("setup_denied")
        return grant

    def _link_signin_grant(self,reader,generation,attempt_id):
        """A sign-in call under the link approval: its own fences, none of Preview's or Launch's."""
        approval=self.signin.link.authorize(reader,effects=True)
        if approval.generation!=generation: raise AccessDenied("setup_denied")
        if not _uuid(attempt_id): raise AccessDenied("signin_not_allowed")
        managed_setup(self.root,approval)
        return approval

    def _signin_grant(self,reader,generation,attempt_id):
        if not self._team_signin(generation): return self._link_signin_grant(reader,generation,attempt_id)
        grant=self.store.authorize(reader,effects=True)
        if grant.provider_signin is None or grant.generation!=generation or not _uuid(attempt_id):
            raise AccessDenied("signin_not_allowed")
        # Provider credential mutation must finish before the canonical config
        # snapshot: even a prepared Preview owns its original frozen inputs.
        request,_=self.store.retained_request(reader)
        if request is not None: raise AccessDenied("signin_preview_retained")
        managed_setup(self.root,grant)
        self._first_team(grant)
        return grant

    def signin_begin(self,reader,generation,attempt_id):
        if not self._effects_lock.acquire(blocking=False): raise AccessUnavailable()
        try:
            return self.signin.begin(reader,self._signin_grant(reader,generation,attempt_id),attempt_id)
        finally: self._effects_lock.release()

    def signin_status(self,reader,generation,attempt_id):
        return self.signin.status(reader,self._signin_grant(reader,generation,attempt_id),attempt_id)

    def signin_code(self,reader,generation,attempt_id,code):
        return self.signin.code(reader,self._signin_grant(reader,generation,attempt_id),attempt_id,code)

    def signin_cancel(self,reader,generation,attempt_id):
        return self.signin.cancel(reader,self._signin_grant(reader,generation,attempt_id),attempt_id)

    def _project_scope(self, grant):
        check_managed_owner(grant.managed_owner, self.root, grant.installation)
        if grant.template == "local-project":
            from ..commands.setup import _local_project
            _local_project(grant.project_directory, forbidden=(self.root, Path(grant.installation), Path(grant.install_directory)))
            if grant.account_directory is not None:
                from ..commands.setup import _account_directory
                _account_directory(grant.account_directory)

    def _guided_here(self,reader):
        """Today's guide never prepares a team on a computer the newer setup started: after the session
        check, ``use_team_run`` there (``started`` or ``team_added``), before any lock or effect."""
        from .owner_source import STARTED, start_state
        self.store.session(reader)
        if start_state(self.root,managed_setup(self.root).installation) in STARTED:
            raise AccessDenied("use_team_run")

    def preview(self,reader,generation,goal):
        self._guided_here(reader)
        if not self._effects_lock.acquire(blocking=False): raise AccessUnavailable()
        try:
            with self.store.preview_lease():
                return self._preview(reader,generation,goal)
        finally: self._effects_lock.release()

    def _preview(self,reader,generation,goal):
        """The Preview itself, run under the effects lock and the preview lease."""
        from ..commands.setup import _fleet_setup, _template_config
        grant=self.store.authorize(reader,effects=True)
        if grant.generation!=generation: raise AccessDenied("setup_denied")
        managed_setup(self.root,grant)
        if grant.provider_signin is not None: self.signin.ready(reader,grant)
        self._first_team(grant)
        self._project_scope(grant)
        _template_config(grant.template,grant.fleet,grant.repository,goal,
            **({"project_directory":grant.project_directory} if grant.project_directory is not None else {}),
            **({"account_directory":grant.account_directory} if grant.account_directory is not None else {}))
        self.store.begin_preview(reader,grant,goal)
        output=_fleet_setup(SimpleNamespace(root=str(self.root),fleet=grant.fleet,seed=False,template=grant.template,
            config=None,repository=grant.repository,project_directory=grant.project_directory,goal=goal,replace_config=False,plan_only=True,
            install_directory=grant.install_directory,account_directory=grant.account_directory))
        record=output.data["update"]
        request,expires_at=self.store.retain(reader,grant,record)
        plan=self._plan(grant,request,expires_at,record["phase"])
        # The exact text Launch approves, read back from the computer, not from the page's box.
        return {**plan,"goal":goal} if grant.messages is not None else plan

    def launch(self,reader,generation,request_id,config_fingerprint,source_revision):
        self._guided_here(reader)
        if not self._effects_lock.acquire(blocking=False): raise AccessUnavailable()
        try:
            from ..git_update import apply_or_continue
            from ..config_plan import read_rendered
            grant=self.store.authorize(reader)
            request={"generation":generation,"request_id":request_id,"config_fingerprint":config_fingerprint,
                     "source_revision":source_revision}
            self.store.request(reader,grant,request)
            _,reserved=self.store.retained_request(reader)
            if reserved: return self.receipt(reader,**request)
            package=managed_setup(self.root,grant)
            self._first_team(grant)
            rendered=read_rendered(self.root,config_fingerprint)
            self._project_scope(grant)
            if grant.provider_signin is not None: self.signin.ready(reader,grant)
            rendered.check_inputs()
            if self.store.reserve(reader,grant,request):
                self.store.authorize(reader,expected=grant)
                apply_or_continue(package.installation,expected_request_id=request_id)
            return self.receipt(reader,**request)
        finally: self._effects_lock.release()

    def receipt(self,reader,generation,request_id,config_fingerprint,source_revision):
        grant=self.store.authorize(reader)
        request={"generation":generation,"request_id":request_id,"config_fingerprint":config_fingerprint,
                 "source_revision":source_revision}
        self.store.request(reader,grant,request)
        record=self.store.operation(grant)
        _,reserved=self.store.retained_request(reader)
        return {"version":3 if grant.template == "local-project" else 2,**request,"state":record["phase"] if record else "unknown",
            **({"managed_owner":True} if grant.managed_owner is not None else {}),
            "launch_reserved":reserved,"config_committed":bool(record and record.get("config_committed")),
            "health_errors":record.get("health_errors",{}) if record else {},
            **({"continuation":_continuation(self.root,grant)} if record and not reserved else {})}
