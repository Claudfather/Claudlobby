"""Explicit source assets for tests; never production resource discovery."""

from pathlib import Path
from dataclasses import replace

from claudlobby.standalone.installation import Installation
from claudlobby.standalone.resources import PackageResources


def source_package() -> PackageResources:
    """Select this isolated test checkout's assets as its package base."""
    root = Path(__file__).resolve().parents[1]
    return PackageResources(
        library=root / "library",
        voices=root / "library" / "voices",
        templates=root / "templates",
        seeds=root,
        native=root / "claudlobby" / "_runtime_scripts",
        system_yaml=root / "claudlobby" / "system.yaml",
        artifact_id="test-source",
        source_revision=None,
        content_sha256="",
    )


def git_package(root: Path) -> PackageResources:
    """Bind pure renderer tests to private managed paths; never launch a runtime.

    Operational tests use current_runtime, which prepares actual config and
    identities. This entry intentionally refuses execution.
    """
    root = Path(root).absolute()
    installation = Installation(root.parent / (".render-installation-" + root.name), root)
    installation.bin.mkdir(parents=True, exist_ok=True)
    installation.cli.write_text("#!/bin/sh\nexit 99\n")
    installation.cli.chmod(0o755)
    return replace(source_package(), installation=installation,
                   artifact_id="", source_revision="a" * 40)


class RecordedQuiet:
    """Reuse the service fixtures' recorded responses and call logs."""

    def session_state(self, *args):
        from claudlobby.supervision_inventory import InventoryError
        answer = self.call("session_state", *args)
        if answer.returncode:
            raise InventoryError("private bot session observation is unavailable")
        return answer.stdout.strip()

    def unit_owner(self, file, directory, *, data=None):
        from claudlobby.standalone.unit_owner import Ownership, owner_status
        if data is not None:
            return owner_status(Path(file), data, str(directory))
        return Ownership(self.call("svc_bot_unit_owned_by", file, directory).returncode)

    def activation_retire(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        return ActivationResult(True, self.call("svc_activation_retire", *args, timeout=timeout).returncode)

    # These recordings contain individual reads and effects only. An unanswered
    # batch must take the ordinary per-unit path. test_update_in_one_go uses the real adapter.
    def observe_units(self, asks):
        return (None,) * len(asks)

    def activation_pause_each(self, caller, pairs, *, timeout=120):
        return (False,) * len(pairs)

    def activation_resume_each(self, triples, *, timeout=60):
        return (False,) * len(triples)

    def activation_pause(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        return ActivationResult(True, self.call("svc_activation_pause", *args, timeout=timeout).returncode)

    def bot_enroll(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        return ActivationResult(True, self.call("svc_bot_enroll_exact", *args, timeout=timeout).returncode)

    def bot_disenroll(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        result = self.call("svc_bot_disenroll_exact", *args, timeout=timeout)
        attempted = not result.returncode or result.stdout.startswith("effect-attempted\n")
        detail = result.stdout.partition("\nrefused: ")[2].strip()
        return ActivationResult(attempted, result.returncode, detail or None)

    def activation_start(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        return ActivationResult(True, self.call("svc_activation_start", *args, timeout=timeout).returncode)

    def activation_resume(self, *args, timeout=30):
        from claudlobby.standalone.supervisor import ActivationResult
        return ActivationResult(True, self.call("svc_activation_resume", *args, timeout=timeout).returncode)

    def reload_manager(self):
        from claudlobby.standalone.supervisor import ManagerReload
        result = self.call("svc_activation_reload")
        return ManagerReload(True, result.returncode, not result.stdout)

    def activation_snapshot(self, file, target):
        from claudlobby.standalone.supervisor import SupervisorRefused, UnitState
        result = self.call("svc_activation_snapshot", file, target)
        if result.returncode:
            raise SupervisorRefused("recorded snapshot refusal")
        return UnitState(*result.stdout.split())

    def caller_status(self, file, target, caller):
        from claudlobby.standalone.supervisor import Caller
        return Caller(self.call("svc_activation_assert_external", file, target, caller).returncode)

    def caller_statuses(self, caller, pairs, *, timeout=30):
        return tuple(self.caller_status(file, target, caller) for file, target in pairs)

    def observe_quiet(self, file, target, group, settle_s):
        from claudlobby.standalone.supervisor import Quiet, SupervisorRefused
        args = (file, target, group, *((str(settle_s),) if settle_s else ()))
        result = self.call("svc_activation_quiet", *args, timeout=30 + settle_s)
        if result.returncode:
            raise SupervisorRefused("recorded quiet refusal")
        return Quiet(result.stdout.strip())
