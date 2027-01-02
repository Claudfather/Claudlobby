"""A computer started with no team, through the updater's own stages.

Rendering, preparation, the reader lease's drain, the Git cutover, publication,
the database, the committed configuration and restore are the code a computer
runs. Only the native layer is a stand-in: units are written to a temporary
directory and a table answers for the user manager, and the operator gate, the
native catalog, the enrollment inventory and the updater's native job are
fakes. The application stages run in this process instead of in a fresh one,
with this checkout's resources bound to the fixture's revision.
"""

from __future__ import annotations

from tests.package_fixtures import RecordedQuiet
import base64
from contextlib import contextmanager, redirect_stderr, suppress
from copy import copy, deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from claudlobby.standalone.supervisor import UnitState
from claudlobby import (
    git_update as updater,
    update_entry,
    update_operation,
    update_services,
)
from claudlobby.active_config import read_current_config
from claudlobby.config_plan import read_rendered
from claudlobby.git_update import UpdateStore, read_update
from claudlobby.standalone.installation import install_launcher, install_updater
from claudlobby.supervision_inventory import FileSnapshot, _json_value
from tests.package_fixtures import source_package
from tests.test_package_resources import _run, _source_installation


REPO = Path(__file__).resolve().parents[1]
LOCK = b"example==1.0 --hash=sha256:" + b"a" * 64 + b"\n"
OWNER_ON = (
    "host:\n  jobs:\n    plane-owner:\n      enroll: true\n"
    "      origin: https://host.example.test\n      tailscale: {tailscale}\n"
    "      tailscale_socket: null\n      socket: {socket}\n"
    "      workspace_issuer: https://accounts.example.test\n"
    "      workspace_origin: https://plane.example.test\n"
)
#: What the settings file says over SSH (owner_setup_consent.py).
OWNER_OFF = "host:\n  jobs:\n    plane-owner:\n      enroll: false\n"


@contextmanager
def nobody_reads():
    """stderr is a pipe whose reader is gone, as after `2>&1 | head` or a closed terminal."""
    reader, writer = os.pipe()
    os.close(reader)
    stream = os.fdopen(writer, "w", buffering=1)
    try:
        with redirect_stderr(stream):
            yield
    finally:
        with suppress(BrokenPipeError):
            stream.close()


def default_on_jobs() -> set[str]:
    """Every host job the shipped system.yaml switches on, but the updater's own unit, which has no script."""
    jobs = yaml.safe_load((REPO / "claudlobby/system.yaml").read_text())["host"]["jobs"]
    return {
        name
        for name, item in jobs.items()
        if (item or {}).get("enroll", True) is not False and (item or {}).get("unit") != "updater"
    }


def job_name(target: str) -> str:
    """claudlobby-plane-daemon.service -> plane-daemon."""
    name = target.removeprefix("claudlobby-")
    for suffix in (".service", ".timer"):
        name = name.removesuffix(suffix)
    return name


def _snapshot(path):
    """An inventory's record of one file."""
    content = path.read_bytes()
    return {
        "path": str(path),
        "resolved": str(path.resolve()),
        "mode": path.stat().st_mode & 0o777,
        "link": None,
        "sha256": hashlib.sha256(content).hexdigest(),
        "content": {"base64": base64.b64encode(content).decode()},
    }


class Native(RecordedQuiet):
    """A Linux user manager's unit table, keyed by unit name."""

    def __init__(self, directory, package):
        self.directory = directory
        self.package = package
        self.states = {}
        self.calls = []

    def native_session(self, bot_dir, label, tmpdir, **kwargs):
        # This installation has a unit table and no tmux process to checkpoint.
        return None

    def properties(self, *names, timeout=30):
        from claudlobby.standalone.supervisor import PropertyRead
        if len(names) == 1 and names[0].startswith("com.claudlobby.update.restart."):
            return PropertyRead(0, self._notice_properties(names[0]), "")
        return PropertyRead.from_process(self.call("svc_inventory_properties", *names, timeout=timeout))

    def catalog(self):
        return f"manager\tLinux\ndirectory\t{self.directory}\n"

    def update_job_exec(self, file, target):
        from claudlobby.standalone.supervisor import ExecStart
        assert target.startswith("com.claudlobby.update.restart.")
        updater = str(self.package.installation.bin / "claudlobby-update")
        return ExecStart(updater, (updater, "_restart-notice"), False)

    def set_restart_notice(self, file, target, *, on):
        from claudlobby.standalone.supervisor import JobEffect
        assert target.startswith("com.claudlobby.update.restart.")
        if not on:
            Path(file).unlink()
        return JobEffect(True, "enabled" if on else "removed")

    def _notice_properties(self, target):
        installation = self.package.installation
        updater = str(installation.bin / "claudlobby-update")
        argv = [updater, "_restart-notice"]
        return "\n".join(f"{key}={value}" for key, value in {
            "Id": target, "LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "enabled",
            "FragmentPath": self.directory / target, "DropInPaths": "", "NeedDaemonReload": "no", "Triggers": "",
            "TriggeredBy": "", "WorkingDirectory": installation.directory, "Environment": "",
            "ExecStart": f"{{ path={updater} ; argv[]={' '.join(argv)} ; }}"}.items())

    def unit_state(self, installed, target):
        return UnitState(*self.state(installed, target).split())

    def state(self, installed, target):
        if target in self.states:
            return self.states[target]
        return (
            "enabled loaded inactive"
            if Path(installed).exists()
            else "not-found not-found inactive"
        )

    def call(self, function, *args, timeout=30):
        self.calls.append((function, args))
        output = ""
        if function == "svc_activation_start":
            self.states[args[1]] = "enabled loaded active"
        elif function == "svc_activation_pause":
            self.states[args[1]] = "masked-runtime masked inactive"
        elif function == "svc_activation_resume":
            self.states[args[1]] = args[2]
        elif function == "svc_activation_retire":
            if os.path.lexists(args[0]):
                return SimpleNamespace(returncode=3, stdout="", stderr="still has a definition")
            self.states.pop(args[1], None)
        elif function == "svc_activation_snapshot":
            output = self.state(args[0], args[1])
        elif function == "svc_activation_quiet":
            output = (
                "inactive\tcgroup-empty"
                if self.state(args[0], args[1]).endswith(" inactive")
                else "unknown"
            )
        # A team's bots (an addition): the lifecycle's readiness fence, then a ready session.
        elif function == "svc_activation_bot_fence":
            output = "30\tfixture-fence"
        elif function == "svc_activation_bot_ready":
            # The offline provider has already completed setup in this disposable home.
            from claudlobby.first_use import _state_file
            bot = Path(args[1])
            state = _state_file((bot / "bot.conf").read_text())
            assert state.resolve().is_relative_to(self.directory.parent.resolve())
            answers = json.loads(state.read_bytes()) if state.exists() else {"hasCompletedOnboarding": True}
            if str(bot) not in answers.setdefault("projects", {}):
                answers["projects"][str(bot)] = {"hasTrustDialogAccepted": True}
                state.parent.mkdir(exist_ok=True, parents=True)
                state.write_text(json.dumps(answers))
            output = "session-ready"
        elif function == "session_state":
            # The socket-only probe sees no tmux server in this stand-in.
            if len(args) == 3:
                output = "absent"
            else:
                _, _, _, installed, target = args
                output = "ready" if self.state(installed, target).endswith(" active") else "absent"
        return SimpleNamespace(returncode=0, stdout=output, stderr="")


def _commit(installation, message):
    _run(["git", "-C", installation.source, "add", "."], installation.data_root)
    _run(
        [
            "git",
            "-C",
            installation.source,
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.invalid",
            "commit",
            "--quiet",
            "-m",
            message,
        ],
        installation.data_root,
    )
    return installation.preflight()


def _family_installation(family, tmp_path):
    """tests/test_package_resources.py's tiny checkout, at the preparation script's paths."""
    from claudlobby.standalone.installation import Installation, write_installation

    fixture = _source_installation(tmp_path / "layout")
    installation = Installation(family / "install", family / "data")
    shutil.copytree(fixture.source, installation.source, symlinks=True)
    installation.bin.mkdir(mode=0o700)
    installation.cli.write_text("# fixture launcher\n")
    installation.data_root.mkdir(mode=0o700)
    write_installation(installation)
    shutil.rmtree(tmp_path / "layout")
    return installation


class Case:
    """One paired, fresh computer: a managed checkout at `before`, with `target` ahead of it."""

    #: What the end of a first start hears from the recorder and the owner service.
    recorder_answers = owner_answers = True

    def __init__(
        self, tmp_path, monkeypatch, *, owner=None, real_job=False, stub_extras=True, home=None
    ):
        """`home`: lay the computer out as the preparation script does, under
        `home/.local/share/claudlobby-browser` (`install`, `data`, and the
        settings at `host-policy/system.yaml`)."""
        from claudlobby.plane.ids import ensure_host_uid
        from claudlobby.plane.owner_access import OwnerAccess

        self.home = home
        if home is None:
            installation = _source_installation(tmp_path)
        else:
            family = home / ".local/share/claudlobby-browser"
            family.mkdir(parents=True, mode=0o700)
            installation = _family_installation(family, tmp_path)
        source = installation.source
        shutil.copy2(
            REPO / "claudlobby/runtime_versions.py",
            source / "claudlobby/runtime_versions.py",
        )
        (source / "claudlobby/_runtime_scripts/supervisor.sh").write_text(
            "# fixture native support\n"
        )
        shutil.copy2(REPO / "claudlobby/git_update.py", source / "claudlobby/git_update.py")
        (source / "requirements-runtime.lock").write_bytes(LOCK)
        self.before = _commit(installation, "Current source")
        (source / "templates/candidate.txt").write_text("target bytes\n")
        self.target = _commit(installation, "Target source")
        _run(
            ["git", "-C", source, "checkout", "--quiet", self.before],
            installation.data_root,
        )
        self.installation, self.root = installation, installation.data_root
        self.python = Path(sys.executable).resolve()
        install_launcher(installation, interpreter=self.python)
        # `real_job`: the updater's own job definition, published where the
        # start publishes it; only its enrollment and run stay stand-ins.
        self.real_job = real_job
        if real_job:
            install_updater(installation, interpreter=self.python)
        self.directory = tmp_path / "native-units"
        self.directory.mkdir()
        self.scope = {"directory": str(self.directory), "manifests": []}
        # Paired: the owner preparation a guide leaves before the first activation.
        self.host_uid = ensure_host_uid(self.root / "state")
        self.access = OwnerAccess.initialize(self.root, before_first_fleet=True)
        settings = (
            tmp_path / "private" / "host.yaml"
            if home is None
            else home / ".local/share/claudlobby-browser/host-policy/system.yaml"
        )
        settings.parent.mkdir(mode=0o700)
        if owner == "on":
            settings.write_text(
                OWNER_ON.format(
                    tailscale=self.python, socket=self.root / "state/owner/owner.sock"
                )
            )
        elif owner == "off":
            settings.write_text(OWNER_OFF)
        self.settings = settings
        self.stub_extras = stub_extras
        self.native = Native(self.directory, self.package(self.before))
        self.trace, self.dispatches = [], []
        self.job_state = "inactive"
        #: An exception the native layer raises for the next job run, once.
        self.refuse_run = None
        self._stand_ins(monkeypatch)

    def _stand_ins(self, monkeypatch):
        """This computer in place of the one the tests run on, until `monkeypatch` is undone."""
        import platform
        from claudlobby import composer, env_tiers, supervision_inventory
        from claudlobby.commands import operator_context

        self.monkeypatch = monkeypatch
        monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(self.settings))
        # The rendering environment of tests/test_config_staging.py.
        monkeypatch.setattr(
            env_tiers,
            "read_tiers",
            lambda paths, bot_name=None, fleet_name=None: [
                env_tiers.EnvTier(name, path, "present" if path.is_file() else "absent")
                for name, path in (
                    ("host", Path.home() / ".env"),
                    ("root", paths.root / ".env"),
                )
            ],
        )
        monkeypatch.setattr(composer, "_host_cpu_count", lambda: 4)
        monkeypatch.setattr(composer, "_git", lambda *_: None)
        if self.stub_extras:
            monkeypatch.setattr(composer._switches, "missing_extra", lambda *_: None)
        # The native layer.
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(
            operator_context, "require_operator_context", lambda root=None, **_kwargs: None
        )
        monkeypatch.setattr(
            supervision_inventory, "Adapter", lambda _package: self.native
        )
        monkeypatch.setattr(update_services, "collect_enrollment", self._inventory)
        # A timer restored to running is held past its catch-up run; that has its
        # own tests in tests/test_update_timer_catch_up.py.
        monkeypatch.setattr(update_services, "_held_start", lambda *_args: None)
        monkeypatch.setattr(updater, "_application_stage", self.stage)
        monkeypatch.setattr(updater, "_independent_quiet", lambda store: None)
        monkeypatch.setattr(updater, "_prepare_job_support", self._job_support)
        monkeypatch.setattr(updater, "_retained_job", lambda store, **kwargs: self._jobs(store))
        monkeypatch.setattr(
            updater, "_authorize_retained_operator", lambda store, adapter, **kwargs: None
        )

    def again(self, monkeypatch=None):
        """This computer as it is now, for tests/prepared_computer.py: its own unit table and lists, so that what
        happens to either changes nothing of the other. With `monkeypatch`, it is the computer in use."""
        case = copy(self)
        case.native, case.monkeypatch = copy(self.native), None
        for owner in (case, case.native):
            for name, value in vars(owner).items():
                if isinstance(value, (dict, list)):
                    setattr(owner, name, deepcopy(value))
        if monkeypatch is not None:
            case._stand_ins(monkeypatch)
        return case

    def package(self, revision):
        """This checkout's resources, bound to the fixture installation at `revision`."""
        return replace(
            source_package(),
            installation=self.installation,
            artifact_id="",
            source_revision=revision,
        )

    def add_target(self, message="Later source"):
        """Commit one more revision ahead of the checked-out one, for an ordinary update."""
        source = self.installation.source
        head = updater._head(self.installation)
        (source / "templates/candidate.txt").write_text(f"{message}\n")
        later = _commit(self.installation, message)
        _run(["git", "-C", source, "checkout", "--quiet", head], self.root)
        return later

    def _inventory(
        self, data_root, declarations, *, adapter=None, only_names=None, absent=None, **_kwargs
    ):
        """The enrollment inventory of the native directory, as the unit table reads it."""
        rows = []
        for declaration in declarations:
            name = declaration.source.name
            if only_names is not None and name not in only_names:
                continue
            installed = self.directory / name
            state = self.native.state(installed, name)
            generated = _snapshot(declaration.source) if declaration.source.exists() else None
            if generated is None:
                copies = [FileSnapshot.read(installed)] if installed.exists() else []
                generated = absent[str(declaration.source)].stand_in(declaration.source, copies)
                if generated is None:
                    continue
                generated = _json_value(asdict(generated))
            rows.append(
                {
                    "target": name,
                    "installed": [_snapshot(installed)] if installed.exists() else [],
                    "generated": generated,
                    "declaration": {
                        "source": str(declaration.source),
                        "scope": declaration.scope,
                        "working_directory": str(declaration.working_directory),
                        "environment": [list(item) for item in declaration.environment],
                        "fleet": declaration.fleet,
                        "bot": declaration.bot,
                        "service": declaration.service,
                    },
                    "properties": [
                        [key, value]
                        for key, value in zip(
                            ("UnitFileState", "LoadState", "ActiveState"), state.split()
                        )
                    ]
                    + [
                        [
                            "Environment",
                            shlex.join(f"{key}={value}" for key, value in declaration.environment),
                        ]
                    ],
                }
            )
        payload = {"units": rows, "observed_files": []}
        return SimpleNamespace(
            require_complete=lambda: SimpleNamespace(payload=lambda: deepcopy(payload))
        )

    def stage(self, store, stage, **options):
        """One application stage and what `_application_stage` keeps of it: a refused edit's reason stays on
        the record, and a stage that worked clears its own earlier error."""
        try:
            result = self._stage(store, stage, **options)
        except updater.MissionConflict as exc:
            record = store.load()
            if record.get("mission_edit") and stage in {"render", "prepare"}:
                updater._keep_stage_error(store, record, stage, str(exc))
            raise
        record = store.load()
        if record is not None and (record.get("stage_error") or {}).get("stage") == stage:
            record.pop("stage_error")
            store.save(record)
            return result if stage == "authorize" else record
        return result

    def _stage(
        self,
        store,
        stage,
        *,
        source=None,
        python=None,
        runtime_fd=None,
        initialization=None,
        convert_sealed=False,
        mission_owner=False,
        settings=False,
        require_basis=None,
    ):
        """One application stage, as update_entry.main runs it, in this process."""
        store._assert_locked()
        if mission_owner:
            assert stage == "authorize" and initialization is None and not convert_sealed
        if settings:
            assert stage == "authorize" and initialization is None and not convert_sealed and not mission_owner
        record = store.load()
        self.trace.append(stage)
        if stage == "authorize":
            pending = updater._pending(record) and not updater._notice_incomplete(record)
            scope = (
                initialization
                if initialization is not None
                else (record.get("initialization_scope") if pending else None)
            )
            revision = updater._head(self.installation)
            if scope is not None:
                authorized = update_entry._authorize_initialization(
                    store, scope, self.package(revision)
                )
            else:
                snapshot = read_current_config(
                    store.root, installation=self.installation, revision=revision
                )
                authorized = update_entry._publication_facts(store, snapshot, self.native)
            return {**authorized, "interpreter": str(self.python)}
        if stage == "retire-render" and record["phase"] == "prepare":
            update_entry._retire_unconsented_render(store)
        elif stage == "retire-render" and record["phase"] == "quiesce":
            update_entry._retire_closed_update(store)
        elif stage == "retire-render":
            update_entry._retire_completed_render(store, self.native, require_basis=require_basis)
        elif stage == "render":
            update_entry._render_candidate(
                store, record, self.package(record["target"])
            )
        elif stage == "connectors":
            # An update runs each stage in a process of its own; this one sets PATH for its process.
            with patch.dict(os.environ):
                update_entry._install_connectors(
                    store, record, self.package(record["target"])
                )
        elif stage == "prepare":
            update_operation.prepare_operation(
                store,
                read_rendered(store.root, record["candidate_render"]),
                self.native,
                Path(record["native_install_directory"]),
                Path(record["host_interpreter"]),
                record["request_id"],
                initialize=record.get("initialization_scope") is not None,
            )
        elif stage == "check-inputs":
            if record.get("update_intent"):
                update_operation.verify_prepared_update(store, self.native)
            else:
                update_operation.look_again(store, self.native)
        elif stage == "quiesce":
            update_operation.quiesce_operation(store, self.native)
        elif stage == "quiet":
            update_operation.assert_operation_quiet(store, self.native)
        elif stage == "publish":
            update_operation.publish_operation(store)
        elif stage == "restore":
            from claudlobby.plane.daemon import socket_path

            # Nothing runs behind these native answers, so the services answer here.
            with (patch("claudlobby.plane.daemon.probe_daemon",
                        lambda path: path == socket_path(self.root) and self.recorder_answers),
                  patch.object(update_operation, "_owner_answers", lambda _service: self.owner_answers)):
                update_operation.restore_operation(store, self.native)
        else:
            raise AssertionError(stage)
        return store.load()

    def _job(self, store):
        directory = Path(store.load()["native_install_directory"])
        if self.real_job:
            from claudlobby.standalone.update_job import update_job_definition

            return update_job_definition(
                self.installation, manager="Linux", domain="", install_directory=directory
            )
        return SimpleNamespace(
            manager="Linux",
            target="claudlobby-update-job.service",
            source=self.installation.bin / "claudlobby-update-job.service",
            installed=directory / "claudlobby-update-job.service",
            content=b"fixture job",
        )

    def _jobs(self, store):
        job = self._job(store)

        def run(*_args, **_kwargs):
            if self.refuse_run is not None:
                refused, self.refuse_run = self.refuse_run, None
                raise refused
            self.dispatches.append(read_update(self.installation)["request_id"])
            return {"dispatch": "started"}

        def prepare(*_args):
            if self.real_job:
                # update_job.prepare_update_job's two writes; enrollment is native.
                from claudlobby.standalone.update_job import _publish_missing

                _publish_missing(job.source, job.content)
                _publish_missing(job.installed, job.content)

        from claudlobby.standalone import update_job
        jobs = SimpleNamespace(
            verify_update_job_runner=lambda *args, **kwargs: {"native_member": True},
            set_restart_notice=update_job.set_restart_notice,
            observe_restart_notice=update_job.observe_restart_notice,
            _definition=lambda *_args, **_kwargs: job,
            prepare_update_job=prepare,
            bind_update_job=lambda *_args: None,
            run_update_job=run,
            observe_update_job=lambda *_args, **_kwargs: {
                "target": job.target,
                "state": self.job_state,
            },
        )
        return jobs, self.installation, self.native

    def _job_support(self, store):
        updater._prepare_quiet_support(store)
        record = store.load()
        job = self._job(store)
        # As the real support records it, so a later continue takes the retained job.
        record["job_support"] = {"fixture": updater._digest(job.content)}
        record["updater_job"] = {
            "manager": job.manager,
            "target": job.target,
            "source": str(job.source),
            "installed": str(job.installed),
            "sha256": updater._digest(job.content),
        }
        store.save(record)
        return self._jobs(store)

    def run_job(self, at=None):
        """The dispatched job: run the frozen operation to its end. `at[n]` runs at the n-th lock poll.

        `self.polls` counts the runtime-lock polls the job made, every one at a gate
        that found the lock held.
        """
        at = dict(at or {})
        real = time.sleep
        count = [0]

        def sleep(seconds):
            if seconds == updater._RUNTIME_POLL:
                count[0] += 1
                action = at.pop(count[0], None)
                if action is not None:
                    action()
            real(seconds)

        with self.monkeypatch.context() as patch:
            patch.setattr(updater, "_RUNTIME_POLL", 0.01)
            patch.setattr(updater, "_RUNTIME_STOP", 20)
            patch.setattr(time, "sleep", sleep)
            # Use the worker's real entry and outcome for dispatched jobs.
            # The direct stage tests can also run without a native dispatch.
            if (read_update(self.installation).get("job_dispatch") or {}).get("state") == "pending":
                updater._run_native_update(self.installation)
                # The worker saves the final outcome in its finally block.
                result = read_update(self.installation)
            else:
                with UpdateStore(self.installation) as store:
                    result = updater.run_prepared_update(store)
        self.polls = count[0]
        assert not at, f"the updater never waited for polls {sorted(at)}"
        return result

    def start(self):
        """Dispatch the no-team first install and run its job to its end."""
        dispatched = updater.apply_or_continue(
            self.installation, target=self.target, initialization=self.scope
        )
        assert dispatched["job"] == {"dispatch": "started"}
        return self.run_job()

    def admit(self):
        """Run later commands in this process as the started computer's own runtime."""
        from claudlobby.paths import Paths
        from claudlobby.runtime_admission import RuntimeIdentity

        identity = RuntimeIdentity(
            self.installation.cli,
            self.installation.native,
            "",
            self.installation,
            self.target,
        )
        self.monkeypatch.setattr(
            RuntimeIdentity, "current", classmethod(lambda cls: identity)
        )
        self.monkeypatch.setenv(
            "CLAUDLOBBY_INSTALLATION", str(self.installation.directory)
        )
        self.monkeypatch.setenv("CLAUDLOBBY_ROOT", str(self.root))
        for key in (
            "CLAUDLOBBY_RELEASE_ID",
            "CLAUDLOBBY_ARTIFACT_ID",
            "CLAUDLOBBY_FLEET",
            "CLAUDLOBBY_UPDATE_SCHEDULED",
        ):
            self.monkeypatch.delenv(key, raising=False)
        return identity, Paths(self.root, package=self.package(self.target))

    def update(self, target):
        """Dispatch an ordinary update to `target` and run its job to its end."""
        dispatched = updater.apply_or_continue(self.installation, target=target)
        assert dispatched["job"] == {"dispatch": "started"}
        return self.run_job()
