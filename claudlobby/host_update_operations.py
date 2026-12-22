"""Selected host update requests through the existing packaged native doors."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess

from .active_config import snapshot_context
from .claude_version import VERSION_PATTERN
from .context import resolve_paths, native_environment
from .env_tiers import ResolverUnavailable, read_tiers, resolve as resolve_env_tiers
from .runtime_admission import (mutation_admission, bound_runtime_release,
                                runtime_release_id, runtime_provenance)
from .host_job_operations import _bind_git_job, HostJobError
from .stdio_json import unique_object
from .supervision_inventory import InventoryError, read_bounded_regular


class HostUpdateError(RuntimeError):
    def __init__(self, reason: str, *, effect_attempted: bool = False):
        self.effect_attempted = effect_attempted
        super().__init__(reason)


@dataclass(frozen=True)
class HostUpdateResult:
    action: str
    release_id: str | None
    dry_run: bool
    outcome: str = "tick_completed"
    source_revision: str | None = None
    config_fingerprint: str | None = None


BINARY_REVIEW_MARKER = "claude-review-required"


def binary_review_required(root: Path) -> bool:
    """Retain the restriction even if the operator directory is lost."""
    for name in ("canary-promotion", BINARY_REVIEW_MARKER):
        try:
            (root / "state" / name).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def _check_pins(env, approved):
    if env.get("CLAUDE_BIN"):
        raise HostUpdateError("CLAUDE_BIN overrides the reviewed executable")
    version = env.get("CLAUDE_UPDATE_VERSION")
    if version and version != approved:
        raise HostUpdateError("requested version differs from binary review")


def _check_tier_pins(path, approved):
    # Check each declaration, including export followed by a tab. Shell launch
    # treats values literally. A later ambiguous line must not mask a pin.
    for line in path.read_bytes().decode("utf-8").split("\n"):
        found = re.fullmatch(r"\s*(?:export\s+)?(CLAUDE_BIN|CLAUDE_UPDATE_VERSION)=(.*)", line)
        if found:
            name, value = found.groups()
            if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                value = value[1:-1]
            _check_pins({name: value}, approved)


def _runtime_review(release, package, env):
    """Admit one standalone executable on an enrolled Git installation."""
    key = "CLAUDLOBBY_RUNTIME_REVIEW"
    env.pop(key, None)
    root = release.installation.data_root
    directory = root / "state/canary-promotion"
    try:
        if not binary_review_required(root):
            return
        # Remember enrollment before reading even an incomplete decision.
        try:
            (root / "state" / BINARY_REVIEW_MARKER).open("xb").close()
        except FileExistsError:
            pass
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_uid != os.getuid()):
            raise HostUpdateError("binary review requires a private operator directory")
        info, raw = read_bounded_regular(directory / "claude.json", 4096)
        if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise HostUpdateError("binary review requires a single private decision file")
    except (OSError, InventoryError) as exc:
        raise HostUpdateError("cannot read binary review or record enrollment") from exc

    try:
        decision = json.loads(raw, object_pairs_hook=unique_object)
        expected = dict(purpose="approve-claude-binary-v1", system=platform.system(),
                        machine=platform.machine(), **runtime_provenance(release))
        digests = {"executable_sha256", "canary_inputs_sha256", "canary_evidence_sha256"}
        if (not isinstance(decision, dict)
                or set(decision) != set(expected) | digests | {"version"}
                or any(not re.fullmatch("[a-f0-9]{64}", decision[name]) for name in digests)
                or not re.fullmatch(VERSION_PATTERN, decision["version"])):
            raise ValueError
    except (TypeError, ValueError, RecursionError) as exc:
        raise HostUpdateError("invalid binary review fields or evidence digests") from exc
    for name, value in expected.items():
        if decision[name] != value:
            raise HostUpdateError(f"binary review differs at {name}")
    if env.get("CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED") != "1":
        raise HostUpdateError("reviewed binaries require staged Claude updates")
    version = decision["version"]
    _check_pins(env, version)
    try:
        for name, item in release.snapshot["fleets"].items():
            ctx = snapshot_context(root, name, item, bot=None, package=package)
            for bot_id, bot in ctx.fleet.bots.items():
                _check_pins(bot.env, version)
                _check_pins(bot.secret_files, version)
                for tier in read_tiers(ctx.paths, bot_name=bot_id):
                    if tier.exists and tier.path is not None:
                        _check_tier_pins(tier.path, version)
    except (ValueError, OSError, ResolverUnavailable) as exc:
        raise HostUpdateError("could not verify fleet pins for binary review") from exc
    env["CLAUDE_UPDATE_VERSION"] = version
    env[key] = hashlib.sha256(raw).hexdigest()


def run_host_update(root: Path, action: str, *, dry_run: bool = False,
                    scheduled: bool = False) -> HostUpdateResult:
    """Run one host updater; a completed tick does not claim every target moved."""
    if action not in ("runtime", "siblings") or (action == "runtime" and dry_run):
        raise HostUpdateError("unsupported host update request")
    name = "claude-update" if action == "runtime" else "update-siblings"
    with mutation_admission(root, expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        paths = resolve_paths(root=root)
        bound_runtime_release(paths.package, generated=False)
        selected_service = None
        if scheduled:
            try:
                _adapter, service, _target, _installed = _bind_git_job(release, name)
            except (HostJobError, InventoryError, ValueError, OSError) as exc:
                raise HostUpdateError("scheduled host update has no verified committed job") from exc
            selected_service = {"environment": dict(service.environment)}
        env = {**os.environ, **native_environment(paths, current=release)}
        script = paths.package.runtime_native / ("update-claude-code.sh" if action == "runtime" else "update-siblings.sh")
        for key in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_NAME",
                    "CLAUDLOBBY_FLEET", "FLEET_ROOT", "CLAUDLOBBY_UPDATE_SCHEDULED"):
            env.pop(key, None)
        if action == "runtime":
            # The unit stamps this flag from the host/root cascade. An explicit
            # operator request must read the SAME switch, including an empty
            # assignment that disarms it, not inherit a caller's ambient value.
            flag = "CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED"
            if scheduled:
                value = selected_service["environment"].get(flag)
                if os.environ.get(flag) != value:
                    raise HostUpdateError("scheduled runtime update switch differs from selected unit")
            else:
                enabled = resolve_env_tiers(paths).get(flag)
                value = enabled.value if enabled is not None else None
            env.pop("CLAUDLOBBY_STAGED_CLAUDE_UPDATE_ENABLED", None)
            if value is not None:
                env[flag] = value
        if action == "runtime" and not release.snapshot["fleets"]:
            # The script cannot see the team list; with no team there is no
            # Claude program to keep current, so it is not called at all.
            return HostUpdateResult(action, runtime_release_id(release), dry_run, "no_fleet",
                                    **runtime_provenance(release))
        if action == "runtime":
            _runtime_review(release, paths.package, env)
        command = [str(script), "--admitted-runtime"]
        if dry_run:
            command.append("--dry-run")
        try:
            result = subprocess.run(command, env=env, capture_output=True, text=True,
                                    check=False, timeout=3600)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HostUpdateError("host update outcome is unknown; inspect its log before retrying",
                                  effect_attempted=True) from exc
        if result.returncode:
            raise HostUpdateError("host update did not complete; inspect its log before retrying",
                                  effect_attempted=True)
        return HostUpdateResult(action, runtime_release_id(release), dry_run, **runtime_provenance(release))
