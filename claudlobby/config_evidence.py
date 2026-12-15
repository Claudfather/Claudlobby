"""Private reader experiment for #3444. No publication or update admission.

A caller must independently pin the generation. Neither a snapshot nor a
restored backup can supply that history. The trial compares only merged
fleet job schedules before host slot placement and an external policy proof.
A match in both categories says nothing about the remaining settings.
"""

from dataclasses import dataclass
import json
import re
from typing import Literal

from .active_config import _fingerprint, _validate_snapshot
from .composer import _resolve_timer_schedule
from .config import is_pos_int
from .config_plan import PlanError, _digest, _json
from .context import Context
from .installation import Installation
from .stdio_json import unique_object


@dataclass(frozen=True)
class _Generation:
    kind: Literal["legacy", "trial"]
    revision: str
    fingerprint: str
    render_fingerprint: str | None = None


@dataclass(frozen=True)
class _Projection:
    schedules_sha256: str | None
    policy_sha256: str | None


def _is_sha256(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_evidence(raw: bytes, installation: Installation, *, expected: _Generation) -> _Projection:
    """Read an immutable copy. Validate the complete fingerprint before adapting the base."""
    try:
        if (not isinstance(raw, bytes) or not isinstance(expected, _Generation)
                or not isinstance(expected.revision, str) or not _is_sha256(expected.fingerprint)):
            raise PlanError
        snapshot = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(snapshot, dict) or snapshot.get("fingerprint") != expected.fingerprint:
            raise PlanError
        if expected.kind == "legacy" and expected.render_fingerprint is None:
            _validate_snapshot(snapshot, installation, expected.revision)
            return _Projection(None, None)

        if expected.fingerprint != _fingerprint(snapshot):
            raise PlanError
        proof = snapshot.pop("settings_evidence", None)
        if (expected.kind != "trial" or not _is_sha256(expected.render_fingerprint)
                or not isinstance(proof, dict) or set(proof) != {
                    "schema", "revision", "render_fingerprint", "schedules_sha256", "policy_sha256"}
                or proof["schema"] != "schedule-trial/1"
                or proof["revision"] != expected.revision
                or proof["render_fingerprint"] != expected.render_fingerprint
                or not _is_sha256(proof["schedules_sha256"]) or not _is_sha256(proof["policy_sha256"])):
            raise PlanError

        # The production validator accepts only the legacy shape. Its parser
        # checks ownership and identities. Never substitute the reader's
        # current defaults for the projection made by the original renderer.
        snapshot["fingerprint"] = _fingerprint(snapshot)
        _validate_snapshot(snapshot, installation, expected.revision)
        return _Projection(proof["schedules_sha256"], proof["policy_sha256"])
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, OverflowError):
        raise PlanError("configuration evidence is invalid or differs from the expected generation") from None


def _job_schedule(job: dict, defaults: dict, *, observability: bool) -> dict:
    """Limit the trial to known schedule inputs. Never include commands or environment values."""
    if (not isinstance(job, dict) or set(job) - {
            "interval", "interval_from", "startup_delay", "schedule", "slot", "persistent",
            "randomized_delay", "enroll", "script", "type", "abandon_children"}
            or any(type(job[key]) is not bool for key in ("enroll", "slot", "persistent") if key in job)
            or any(not is_pos_int(job[key]) for key in ("interval", "startup_delay") if key in job)
            or type(job.get("randomized_delay", 0)) is not int or job.get("randomized_delay", 0) < 0):
        raise ValueError
    if "interval_from" in job:
        section = defaults.get("observability", {})
        if (job["interval_from"] != "observability.pulse_interval"
                or not isinstance(section, dict)
                or ((observability or "pulse_interval" in section)
                    and not is_pos_int(section.get("pulse_interval")))):
            raise ValueError
    if "schedule" in job and not re.fullmatch(
            r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* (?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?",
            job["schedule"]):
        raise ValueError
    return {"schedule": _resolve_timer_schedule(job, defaults), "slot": job.get("slot", False),
            "persistent": job.get("persistent", False), "randomized_delay": job.get("randomized_delay", 0),
            "enroll": job.get("enroll", True)}


def _settings_projection(contexts: dict[str, Context], *, fleets: tuple[str, ...],
                         policy_sha256: str | None) -> _Projection:
    """Use one renderer's parsed contexts and its separate, nonsecret policy proof."""
    if policy_sha256 is not None and not _is_sha256(policy_sha256):
        raise PlanError("invalid policy proof")
    if (not isinstance(fleets, tuple) or len(fleets) != len(contexts)
            or not all(isinstance(name, str) and name for name in fleets) or set(fleets) != contexts.keys()):
        return _Projection(None, None)
    schedules = {}
    try:
        for name, context in contexts.items():
            system = context.fleet.system_defaults
            if (not isinstance(name, str) or not name or name != context.fleet.name
                    or type(system.enabled) is not bool or type(system.timers) is not bool
                    or type(system.observability) is not bool):
                raise ValueError
            if not (system.enabled and system.timers):
                schedules[name] = None
                continue
            jobs = context.merged_defaults.get("jobs")
            if not isinstance(jobs, dict) or not jobs or not all(isinstance(key, str) and key for key in jobs):
                raise ValueError
            schedules[name] = {
                key: _job_schedule(job, context.merged_defaults, observability=system.observability)
                for key, job in jobs.items()
            }
        return _Projection(_digest(_json(schedules)), policy_sha256)
    except (AttributeError, ValueError, TypeError):
        return _Projection(None, policy_sha256)


def _compare_evidence(before: _Projection, after: _Projection) -> dict[str, str]:
    def compare(left, right):
        if not _is_sha256(left) or not _is_sha256(right):
            return "unknown"
        return "same" if left == right else "changed"

    return {"schedules": compare(before.schedules_sha256, after.schedules_sha256),
            "policy": compare(before.policy_sha256, after.policy_sha256)}
