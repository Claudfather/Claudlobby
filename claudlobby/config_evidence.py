"""Private reader experiment for #3444. No publication or update admission.

A caller must independently pin the generation. Neither a snapshot nor a
restored backup can supply that history. The trial compares merged job schedules
before host slot placement, an external policy proof and the permission mode, effort and
model selectors seen by each renderer. Only live render contexts supply the
last category. A separate trial compares two whole rendered files per bot.
A match says nothing about the remaining settings.
"""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shlex
from typing import Literal

from . import config
from .active_config import _fingerprint, _validate_snapshot, snapshot_from_plan
from .composer import LEAF_MANAGER_GATED_JOBS, _claude_flags, _resolve_timer_schedule
from .config_plan import PlanError, RenderedConfiguration, _digest, _json
from .context import Context
from .installation import Installation, InstallationError, checkout_revision
from .known_values import KNOWN_EFFORTS, VALID_PERMISSION_MODES, is_known_model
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
    models_sha256: str | None = None
    effort_sha256: str | None = None
    permission_mode_sha256: str | None = None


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
                or proof["schema"] != "schedule-trial/2"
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
            or any(not config.is_pos_int(job[key]) for key in ("interval", "startup_delay") if key in job)
            or type(job.get("randomized_delay", 0)) is not int or job.get("randomized_delay", 0) < 0):
        raise ValueError
    if "interval_from" in job:
        section = defaults.get("observability", {})
        if (job["interval_from"] != "observability.pulse_interval"
                or not isinstance(section, dict)
                or ((observability or "pulse_interval" in section)
                    and not config.is_pos_int(section.get("pulse_interval")))):
            raise ValueError
    if "schedule" in job and not re.fullmatch(
            r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* (?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?",
            job["schedule"]):
        raise ValueError
    return {"schedule": _resolve_timer_schedule(job, defaults), "slot": job.get("slot", False),
            "persistent": job.get("persistent", False), "randomized_delay": job.get("randomized_delay", 0),
            "enroll": job.get("enroll", True)}


def _literal_word(word: str) -> bool:
    # zsh expands a leading = even though shlex leaves it bare.
    return isinstance(word, str) and not word.startswith("=") and shlex.quote(word) == word


def _selector_digest(contexts: dict[str, Context],
                     option: Literal["--model", "--effort", "--permission-mode"]) -> str | None:
    """Bind one emitted option across all bots. Never infer a provider default for an omitted flag."""
    skip = "--dangerously-skip-permissions"
    options = (option, skip) if option == "--permission-mode" else (option,)
    values = {}
    for fleet, context in contexts.items():
        if not context.fleet.bots:
            return None
        values[fleet] = {}
        for name, bot in context.fleet.bots.items():
            if (not isinstance(name, str) or not name or name != bot.bot_id
                    or bot.agent_cli != "claude" or bot.extra_flags
                    or not isinstance(bot.env, dict) or "CLAUDE_FLAGS" in bot.env or "CLAUDE_FLAGS" in bot.secret_files):
                return None
            if any(not _literal_word(ch) or ch.startswith("-") for ch in bot.channels):
                return None
            # The shell sees the joined fragments. Quotes can hide another
            # selector, so accept only literal words separated by plain spaces.
            selectors = []
            for flag in _claude_flags(bot):
                for word in flag.split(" "):
                    if word == "--" or not _literal_word(word):
                        return None
                    if word.partition("=")[0] in options:
                        selectors.append(flag)
            # The bare skip flag is a separate choice, even from an explicit bypass mode.
            if selectors == [skip]:
                values[fleet][name] = skip
                continue
            if len(selectors) != 1 or not selectors[0].startswith(option + " "):
                return None
            value = selectors[0].removeprefix(option + " ")
            if option == "--permission-mode":
                if value not in VALID_PERMISSION_MODES:
                    return None
            elif option == "--effort":
                if value not in KNOWN_EFFORTS:
                    return None
            elif value == "default" or not is_known_model(value):
                return None
            values[fleet][name] = value
    return _digest(_json(values)) if values else None


def _settings_projection(contexts: dict[str, Context], *, fleets: tuple[str, ...],
                         source_revision: str, policy_sha256: str | None) -> _Projection:
    """Compare only the independent renderer's own complete set of contexts."""
    if policy_sha256 is not None and not _is_sha256(policy_sha256):
        raise PlanError("invalid policy proof")
    if (not isinstance(source_revision, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_revision)
            or not isinstance(fleets, tuple) or not isinstance(contexts, dict) or len(fleets) != len(contexts)
            or not all(isinstance(name, str) and name for name in fleets) or set(fleets) != contexts.keys()):
        return _Projection(None, None)

    # A restored snapshot supplies its old revision at the same install path.
    # Check the executing parser's clean checkout independently of that label.
    try:
        parser = Path(config.__file__).resolve()
        if contexts:
            package = contexts[fleets[0]].paths.package
            if (package.source_revision != source_revision or package.installation is None
                    or package.system_yaml != parser.with_name("system.yaml")
                    or any(ctx.fleet.name != name or ctx.paths.package != package for name, ctx in contexts.items())):
                return _Projection(None, None)
        if checkout_revision(parser.parents[1], clean=True) != source_revision:
            return _Projection(None, None)
    except (AttributeError, InstallationError, OSError, RuntimeError):
        return _Projection(None, None)

    schedules = {}
    try:
        for name, context in contexts.items():
            fleet = context.fleet
            system = fleet.system_defaults
            if (type(system.enabled) is not bool or type(system.timers) is not bool
                    or type(system.observability) is not bool
                    or fleet.sweep_enabled() or fleet.briefing_enabled()):
                # Independently scheduled sweeps and briefings are outside this trial.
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
            # The composer ranks even suppressed jobs for slot placement,
            # but a singleton fleet does not receive their units.
            if not fleet.leaf_manager_bots():
                for key in LEAF_MANAGER_GATED_JOBS.intersection(jobs):
                    schedules[name][key]["suppressed"] = True
        schedules_sha256 = _digest(_json(schedules))
    except (AttributeError, ValueError, TypeError):
        schedules_sha256 = None
    return _Projection(schedules_sha256, policy_sha256,
                       _selector_digest(contexts, "--model"), _selector_digest(contexts, "--effort"),
                       _selector_digest(contexts, "--permission-mode"))


def _compare_evidence(before: _Projection, after: _Projection) -> dict[str, str]:
    def compare(left, right):
        if not _is_sha256(left) or not _is_sha256(right):
            return "unknown"
        return "same" if left == right else "changed"

    return {"schedules": compare(before.schedules_sha256, after.schedules_sha256),
            "policy": compare(before.policy_sha256, after.policy_sha256),
            "models": compare(before.models_sha256, after.models_sha256),
            "effort": compare(before.effort_sha256, after.effort_sha256),
            "permission_mode": compare(before.permission_mode_sha256, after.permission_mode_sha256)}


_POLICY_FILES = {"instructions": "CLAUDE.md", "settings": ".claude/settings.local.json"}


def _policy_files(snapshot: dict, installation: Installation, rendered: RenderedConfiguration | None = None):
    """Use frozen contexts for owners only. File states bind the original digest and mode."""
    contexts = _validate_snapshot(snapshot, installation)
    outputs = {item["target"]: item["state"] for item in snapshot["owned_outputs"]}
    # Snapshot validation rejects duplicate strings, but Path also accepts
    # other spellings of the same target (e.g. a redundant './').
    if any(str(Path(target)) != target for target in outputs):
        raise PlanError
    files = {}
    for fleet, context in contexts.items():
        if not context.fleet.bots:
            raise PlanError
        for bot, declaration in context.fleet.bots.items():
            if not bot or bot == ".." or Path(bot).name != bot or declaration.agent_cli != "claude":
                raise PlanError
            directory = context.paths.bot_runtime(bot)
            row = {}
            for category, name in _POLICY_FILES.items():
                # Consume each required target once, even across fleet roots.
                state = outputs.pop(str(directory / name))
                if state["kind"] != "file":
                    raise PlanError
                if rendered is not None:
                    rendered.blob(state["sha256"])
                row[category] = state
            files[fleet, bot, directory] = row
    return files


def _compare_staged_policy(current: dict, rendered: RenderedConfiguration, *,
                           installation: Installation, current_fingerprint: str,
                           render_fingerprint: str) -> dict[str, str]:
    """Compare pinned rendered files only. This cannot establish effective policy or admit an update."""
    unknown = dict.fromkeys(_POLICY_FILES, "unknown")
    try:
        if (current["fingerprint"] != current_fingerprint or rendered.fingerprint != render_fingerprint
                or rendered.directory != installation.data_root / "state/update-work/render"
                or len(set(rendered.fleets)) != len(rendered.fleets)):
            return unknown
        before = _policy_files(current, installation)
        candidate = snapshot_from_plan(rendered, installation, rendered.revision)
        after = _policy_files(candidate, installation, rendered)
        if not before or before.keys() != after.keys():
            return unknown
        result = {}
        for category in _POLICY_FILES:
            changed = any(before[owner][category] != after[owner][category] for owner in before)
            result[category] = "changed" if changed else "same"
        return result
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, OverflowError):
        return unknown
