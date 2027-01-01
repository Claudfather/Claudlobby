"""Bind staged native units to the configuration that actually rendered them.

The plist is the compositor's structured output for a unit family; its identity
and environment supply the declaration, not a second fleet-config parser.
Both platform variants are hashed. Enrollment still independently checks the
installed/effective definition before any activation effect.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import plistlib
import re
import shlex
from typing import Literal

from .config_plan import PlanError, RenderedConfiguration
from .activation_state import ActivationError
from .supervision_inventory import AbsentSource, UnitDeclaration, is_unit_template
from .runtime_admission import unit_systemd_command, unit_systemd_environment


def _systemd_fields(content: bytes) -> dict:
    section, fields = None, {}
    for raw in content.decode().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, separator, value = line.partition("=")
        if not separator:
            raise ValueError("unsupported generated native field")
        fields.setdefault((section, key), []).append(value)
    return fields


def _systemd_environment(fields: dict) -> dict:
    result = {}
    for value in fields.get(("Service", "Environment"), []):
        assignments = shlex.split(value)
        if len(assignments) != 1:
            raise ValueError("ambiguous generated native environment")
        key, separator, text = assignments[0].partition("=")
        text = text.replace("%%", "%")
        if (not separator or key in result
                or unit_systemd_environment(key, text) != "Environment=" + value):
            raise ValueError("unsupported generated native environment")
        result[key] = text
    return result


def _git_family(files, definition, *, destination, scope, phase, fleet, bot, enroll):
    from .standalone.installation import parse_git_unit_argv
    admission = parse_git_unit_argv(definition["ProgramArguments"])
    stem, directory = definition["Label"], definition["WorkingDirectory"]
    if (admission.unit != stem or admission.phase != phase
            or not Path(directory).is_absolute()):
        raise ValueError("unbound Git native family")
    service_fields = _systemd_fields(files[stem + ".service"][0])
    if (service_fields.get(("Service", "ExecStart")) != [unit_systemd_command(admission.argv)]
            or service_fields.get(("Service", "WorkingDirectory")) != [directory]):
        raise ValueError("systemd service bypasses its Git entry")
    linux_environment = _systemd_environment(service_fields)
    result = []
    for name, (content, mode) in sorted(files.items()):
        timer = name.endswith(".timer")
        if timer:
            fields = _systemd_fields(content)
            if fields.get(("Timer", "Unit"), [stem + ".service"]) != [stem + ".service"]:
                raise ValueError("timer names another native service")
        result.append({"source": str(destination / name), "scope": scope, "phase": phase,
                       "working_directory": directory,
                       "environment": definition["EnvironmentVariables"] if name.endswith(".plist") else linux_environment,
                       "fleet": fleet, "bot": bot, "enroll": enroll,
                       "admission": None if timer else {"kind": "git-native-v1", "unit": admission.unit,
                           "mode": admission.mode, "argv": list(admission.argv), "command": list(admission.command)},
                       "service": stem + ".service" if timer else None,
                       "platform": "Darwin" if name.endswith(".plist") else "Linux",
                       "sha256": hashlib.sha256(content).hexdigest(), "mode": mode})
    return result


def unit_family(files: dict[str, tuple[bytes, int]], *, destination: Path,
                scope: str, phase: str, fleet: str | None = None,
                bot: str | None = None, enroll: bool = True) -> list[dict]:
    """Freeze one already rendered service, optionally with a Linux timer."""
    plists = [name for name in files if name.endswith(".plist")]
    if len(plists) != 1 or phase not in {"producers", "bots", "ingest"}:
        raise PlanError("unit family needs one structured definition and an explicit phase")
    plist = plists[0]
    stem = plist.removesuffix(".plist")
    if set(files) not in ({plist, stem + ".service"},
                          {plist, stem + ".service", stem + ".timer"}):
        raise PlanError("partial or unexpected staged unit family")
    try:
        definition = plistlib.loads(files[plist][0])
        environment = definition["EnvironmentVariables"]
        if (not environment.get("CLAUDLOBBY_INSTALLATION")
                or any(key in environment for key in ("CLAUDLOBBY_RELEASE_ID", "CLAUDLOBBY_ARTIFACT_ID"))):
            raise ValueError("managed Git native identity required")
        return _git_family(files, definition, destination=destination, scope=scope,
                           phase=phase, fleet=fleet, bot=bot, enroll=enroll)
    except (ValueError, TypeError, KeyError, ActivationError, plistlib.InvalidFileException) as exc:
        raise PlanError("staged unit is not bound to its Git native entry") from exc


def template_units(templates: dict[str, tuple[bytes, int]], families: list[dict], *,
                   destination: Path, scope: str,
                   fleet: str | None) -> list[dict]:
    """Freeze the fleet's Linux failure template beside the job units naming it (#2522).

    A template has no plist and no admission: systemd starts its instances
    when a unit names it in OnFailure=, and activation only publishes and
    parks its file. It claims the identity every family beside it declares,
    which its own reviewed bytes must spell line for line.
    """
    identity_keys = {"CLAUDLOBBY_ROOT", "FLEET_ROOT", "CLAUDLOBBY_INSTALLATION",
                     "CLAUDLOBBY_CLI", "CLAUDLOBBY_NATIVE_DIR", "CLAUDLOBBY_LIBRARY_DIR"}
    identities = {json.dumps([item["working_directory"],
                  {key: value for key, value in item["environment"].items() if key in identity_keys}],
                  sort_keys=True) for item in families}
    if scope != "fleet" or not fleet or len(identities) != 1:
        raise PlanError("a unit template needs one fleet identity from the job units naming it")
    working_directory, environment = families[0]["working_directory"], families[0]["environment"]
    # Templates inherit actual Linux bindings, not launchd-only HOME/PATH.
    linux = next(item for item in families if item["platform"] == "Linux")
    working_directory, environment = linux["working_directory"], linux["environment"]
    result = []
    for name, (content, mode) in sorted(templates.items()):
        try:
            lines = set(content.decode("utf-8").splitlines())
            fields = _systemd_fields(content)
            actual_environment = _systemd_environment(fields)
            if (fields.get(("Service", "WorkingDirectory")) != [working_directory]
                    or any(actual_environment.get(key) != value for key, value in environment.items()
                           if key in identity_keys)):
                raise ValueError("unbound Git template")
            environment = actual_environment
        except UnicodeDecodeError as exc:
            raise PlanError("unit template is not UTF-8") from exc
        except ValueError as exc:
            raise PlanError("unit template differs from its Git identity") from exc
        if (f"WorkingDirectory={working_directory}" not in lines
                or any(unit_systemd_environment(key, value) not in lines
                       for key, value in environment.items())):
            raise PlanError("unit template differs from its fleet identity")
        result.append({"source": str(destination / name), "scope": scope, "phase": "producers",
                       "working_directory": working_directory,
                       "environment": dict(environment), "fleet": fleet, "bot": None,
                       "enroll": True, "admission": None, "service": None, "platform": "Linux",
                       "sha256": hashlib.sha256(content).hexdigest(), "mode": mode})
    return result


def job_units(files: dict[str, tuple[bytes, int]], *, destination: Path, scope: str,
              fleet: str | None = None,
              resident_phases: dict[str, str] | None = None) -> list[dict]:
    """Read complete compositor output, including its existing DORMANT owner.

    Resident phases explicitly name declared host jobs; no installed unit
    is classified by guessing from a filename. Timers are always producers.
    A systemd template (``prefix@.service``) is the one file without a plist.
    """
    resident_phases = resident_phases or {}
    dormant = {line.strip() for line in files.get("DORMANT", (b"", 0))[0].decode().splitlines()
               if line.strip() and not line.lstrip().startswith("#")}
    native = {name: item for name, item in files.items()
              if name.endswith((".plist", ".service", ".timer"))}
    templates = {name: native.pop(name) for name in sorted(native) if is_unit_template(name)}
    result = []
    for plist in sorted(name for name in native if name.endswith(".plist")):
        stem = plist.removesuffix(".plist")
        family = {name: native.pop(name) for name in
                  (plist, stem + ".service", stem + ".timer") if name in native}
        timed = stem + ".timer" in family
        result.extend(unit_family(family, destination=destination, scope=scope,
                                  phase="producers" if timed else resident_phases.get(stem, "producers"),
                                  fleet=fleet, enroll=stem not in dormant))
    if native:
        raise PlanError("staged service/timer has no complete structured unit family")
    if templates:
        result.extend(template_units(templates, result, destination=destination, scope=scope,
                                     fleet=fleet))
    return result


def validate_git_units(units: list[dict], installation) -> None:
    """Validate committed native bindings without a release or current source reads."""
    from .standalone.installation import parse_git_unit_argv
    fields = {"source", "scope", "phase", "working_directory", "environment", "fleet", "bot",
              "enroll", "admission", "service", "platform", "sha256", "mode"}
    if not isinstance(units, list):
        raise PlanError("effective configuration native units are invalid")
    expected = {"CLAUDLOBBY_ROOT": str(installation.data_root),
                "CLAUDLOBBY_INSTALLATION": str(installation.directory),
                "CLAUDLOBBY_CLI": str(installation.cli), "CLAUDLOBBY_NATIVE_DIR": str(installation.native),
                "CLAUDLOBBY_LIBRARY_DIR": str(installation.source / "library")}
    by_source = {}
    for item in units:
        if not isinstance(item, dict) or set(item) != fields:
            raise PlanError("effective configuration native unit fields are invalid")
        source, directory, env = item["source"], item["working_directory"], item["environment"]
        path = Path(source) if isinstance(source, str) else None
        working = Path(directory) if isinstance(directory, str) else None
        if (path is None or not path.is_absolute() or ".." in path.parts
                or source in by_source or working is None or not working.is_absolute()
                or ".." in working.parts or item["platform"] not in {"Linux", "Darwin"}
                or item["scope"] not in {"host", "fleet", "bot"}
                or item["phase"] not in {"bots", "ingest", "producers"}
                or (item["scope"] == "bot") != (item["phase"] == "bots")
                or type(item["enroll"]) is not bool
                or type(item["mode"]) is not int or item["mode"] & ~0o777
                or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                or not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
                or any(key in env for key in ("CLAUDLOBBY_RELEASE_ID", "CLAUDLOBBY_ARTIFACT_ID"))):
            raise PlanError("effective configuration native unit identity is invalid")
        by_source[source] = item
        if any(env.get(key) != value for key, value in expected.items()):
            raise PlanError("effective native unit belongs to another installation")
        if ((item["scope"] in {"fleet", "bot"} and not isinstance(item["fleet"], str))
                or item["scope"] == "host" and item["fleet"] is not None
                or (item["scope"] == "bot") != isinstance(item["bot"], str)):
            raise PlanError("effective native unit fleet/bot binding is invalid")
        suffix = ".plist" if item["platform"] == "Darwin" else ".service"
        admission = item["admission"]
        if path.suffix == ".timer":
            if item["platform"] != "Linux" or admission is not None or item["service"] != path.stem + ".service":
                raise PlanError("effective timer has an invalid service binding")
        elif is_unit_template(path.name):
            if item["platform"] != "Linux" or admission is not None or item["service"] is not None:
                raise PlanError("effective native template is invalid")
        else:
            if (path.suffix != suffix or item["service"] is not None
                    or not isinstance(admission, dict)
                    or set(admission) != {"kind", "unit", "mode", "argv", "command"}
                    or admission["kind"] != "git-native-v1"):
                raise PlanError("effective native unit has no Git entry")
            try:
                parsed = parse_git_unit_argv(admission["argv"])
            except ValueError as exc:
                raise PlanError("effective native unit has an invalid Git entry") from exc
            if (parsed.argv[0] != str(installation.cli) or parsed.root != installation.data_root
                    or parsed.unit != path.stem or parsed.phase != item["phase"]
                    or parsed.unit != admission["unit"] or parsed.mode != admission["mode"]
                    or list(parsed.command) != admission["command"]):
                raise PlanError("effective native command differs from its Git entry")
    for timer in (item for item in units if item["service"] is not None):
        service = by_source.get(str(Path(timer["source"]).with_name(timer["service"])))
        if (service is None or any(timer[key] != service[key] for key in
                ("scope", "phase", "fleet", "bot", "working_directory", "environment", "enroll"))):
            raise PlanError("effective timer has no matching native service")


class UnitDriftError(PlanError):
    """Generated units that differ from the committed configuration, each one named (#2945).

    Each row of `rows` gives a unit's `path` and its `state`: `missing`, or
    `changed` and what changed. Rows read against a candidate (`against`) also
    say whether that candidate keeps the unit or drops it.
    """

    def __init__(self, rows):
        self.rows = tuple(dict(row) for row in rows)
        named = []
        for row in self.rows:
            clause = row["state"]
            if "candidate" in row:
                clause += f"; the candidate {row['candidate']} it"
            named.append(f"{row['path']} ({clause})")
        subject = ("a service file is not as it was published" if len(self.rows) == 1
                   else f"{len(self.rows)} service files are not as they were published")
        super().__init__(f"{subject}: {', '.join(named)}")

    @property
    def way_out(self) -> str:
        """What puts these files right, for whoever is refused."""
        states = {row["state"] for row in self.rows}
        steps = []
        if _NO_FOLDER in states:
            steps.append("bring a missing bot folder back from a backup")
        if states - {"missing", _NO_FOLDER}:
            steps.append("move your version of a changed file away")
        if states != {_NO_FOLDER}:
            steps.append("run claudlobby config apply: it puts a missing file back as it was published")
        said = ", then ".join(steps)
        return said[0].upper() + said[1:]

    def against(self, candidate: dict, platform: str) -> UnitDriftError:
        """The same rows, each saying whether `candidate` keeps that unit or drops it."""
        kept = {item["source"] for item in candidate["units"] if item["platform"] == platform}
        return UnitDriftError({**row, "candidate": "keeps" if row["path"] in kept else "drops"}
                              for row in self.rows)


#: A bot's service file is gone with its whole folder. What the bot kept there no update can write again.
_NO_FOLDER = "missing with the bot's folder"


def _unit_drift(source: Path, item: dict) -> str | None:
    """How a generated unit differs from its committed row, or None when it matches."""
    if source.is_symlink():
        return "changed: a symbolic link"
    if source.parent.resolve() != source.parent:
        return "changed: its directory is redirected"
    if not source.is_file():
        return ("changed: not a regular file" if source.exists()
                else _NO_FOLDER if item["scope"] == "bot" and not source.parent.exists() else "missing")
    changed = [name for name, differs in (
        ("bytes", hashlib.sha256(source.read_bytes()).hexdigest() != item["sha256"]),
        ("mode", source.stat().st_mode & 0o777 != item["mode"])) if differs]
    return "changed: other " + " and ".join(changed) if changed else None


def current_git_declarations(snapshot: dict, platform: str,
                             absent: dict[str, AbsentSource] | None = None) -> tuple[UnitDeclaration, ...]:
    """Inventory declarations from committed metadata and exact generated bytes.

    Every unit is read before a refusal, so the refusal names each one that
    differs, not the first alone (#2945). ``absent`` is for `config apply`, which
    writes a missing file again: such a file is put in there by its path, with what
    the publication recorded of it, and does not refuse. A changed one still does.
    """
    from .standalone.installation import Installation
    if platform not in {"Linux", "Darwin"}:
        raise PlanError("unsupported supervision platform")
    installation = Installation(Path(snapshot["installation"]), Path(snapshot["data_root"]))
    validate_git_units(snapshot["units"], installation)
    result, drifted = [], []
    for item in snapshot["units"]:
        if item["platform"] != platform:
            continue
        source = Path(item["source"])
        state = _unit_drift(source, item)
        if state == "missing" and absent is not None:
            absent[str(source)] = AbsentSource(item["sha256"], item["mode"])
        elif state is not None:
            drifted.append({"path": str(source), "state": state})
            continue
        result.append(unit_declaration(item))
    if drifted:
        raise UnitDriftError(drifted)
    return tuple(result)


def unit_declaration(item: dict) -> UnitDeclaration:
    """Project validated unit metadata. The caller still needs file evidence."""
    return UnitDeclaration(Path(item["source"]), item["scope"], Path(item["working_directory"]), "",
                           tuple(sorted(item["environment"].items())), item["fleet"],
                           item["bot"], item["service"])


def staged_git_declarations(snapshot, rendered, platform):
    """Read exact pending unit bytes without requiring their live destination."""
    if platform not in {"Linux", "Darwin"}:
        raise PlanError("unsupported supervision platform")
    from .standalone.installation import Installation
    installation = Installation(Path(snapshot["installation"]), Path(snapshot["data_root"]))
    validate_git_units(snapshot["units"], installation)
    if (rendered.data_root != installation.data_root or rendered.revision != snapshot["revision"]
            or rendered.effects.get("units") != snapshot["units"]):
        raise PlanError("staged native declarations differ from candidate configuration")
    changes = {change.target: change.after for change in rendered.changes}
    result = []
    for item in snapshot["units"]:
        if item["platform"] != platform:
            continue
        source = Path(item["source"])
        after = changes.get(str(source))
        if after is None:
            parent = changes.get(str(source.parent), {})
            after = parent.get("files", {}).get(source.name) if parent.get("kind") == "tree" else None
        if after is None or any(after.get(key) != item[key] for key in ("sha256", "mode")):
            raise PlanError("staged native definition differs from candidate metadata")
        content = rendered.blob(item["sha256"])
        result.append((unit_declaration(item), item, content))
    return tuple(result)


def _compare_staged_git_units(current: dict, rendered: RenderedConfiguration, platform: str, *,
                              installation, current_fingerprint: str,
                              render_fingerprint: str) -> Literal["same", "changed", "unknown"]:
    """Compare only native declarations for #3444. This grants no update authority.

    The caller supplies independently pinned generations. Validated contexts
    establish the owners and paths only. All compared values come from the
    original rows, including dormant jobs and inherited settings.
    """
    import yaml
    from .active_config import _validate_snapshot, snapshot_from_plan
    from .composer import LEAF_MANAGER_GATED_JOBS, _timers_manifest_text, job_failed_template
    try:
        if current["fingerprint"] != current_fingerprint or rendered.fingerprint != render_fingerprint:
            return "unknown"
        candidate = snapshot_from_plan(rendered, installation, rendered.revision)
        staged = staged_git_declarations(candidate, rendered, platform)
        before = {row["source"]: row for row in current["units"] if row["platform"] == platform}
        after = {row["source"]: row for _, row, _ in staged}

        # Snapshot validation binds each row to an output. Check the converse
        # for direct bot files and timer trees, excluding skill and tool assets.
        suffixes = (".plist",) if platform == "Darwin" else (".service", ".timer")
        shared = ("scope", "phase", "fleet", "bot", "working_directory", "enroll", "admission")
        host_timers = str(installation.data_root / "runtime/_host/timers")
        fleet_manifests = {"DORMANT", "BRIEFING_EXPECTED"}
        for snapshot, rows in ((current, before), (candidate, after)):
            # Validation binds each present bot row to its exact native file.
            # Require a row for every bot declared by this side's own roster.
            contexts = _validate_snapshot(snapshot, installation)
            bots = {(fleet, bot) for fleet, ctx in contexts.items() for bot in ctx.fleet.bots}
            if bots != {(row["fleet"], row["bot"]) for row in rows.values() if row["scope"] == "bot"}:
                return "unknown"
            # Every Git entry has a service and plist. Linux also needs one
            # timer per scheduled job and one failure template per such fleet.
            families = {"Linux": {}, "Darwin": {}}
            scheduled = {fleet: {} for fleet in contexts}
            required_linux, declared_linux = set(), set()
            for row in snapshot["units"]:
                # Only scheduled fleet jobs can be composed but dormant.
                if not row["enroll"] and (row["scope"] != "fleet" or is_unit_template(Path(row["source"]).name)):
                    return "unknown"
                if row["admission"] is None:
                    declared_linux.add(row["source"])
                    continue
                if row["scope"] == "fleet" and row["admission"]["mode"] != "oneshot":
                    return "unknown"
                stem = row["source"].rsplit(".", 1)[0]
                families[row["platform"]][stem] = tuple(row[key] for key in shared)
                if row["admission"]["mode"] == "oneshot":
                    required_linux.add(stem + ".timer")
                    if row["scope"] == "fleet":
                        scheduled[row["fleet"]][row["admission"]["unit"]] = row["enroll"]
                        prefix = contexts[row["fleet"]].fleet.service_prefix
                        required_linux.add(str(Path(stem).with_name(job_failed_template(prefix))))
            if families["Linux"] != families["Darwin"] or required_linux != declared_linux:
                return "unknown"
            timers = {}
            owned = set()
            for output in snapshot["owned_outputs"]:
                target, state = output["target"], output["state"]
                if state["kind"] == "file" and target.endswith(suffixes):
                    owned.add(target)
                elif state["kind"] == "tree" and Path(target).name == "timers":
                    timers[target] = state["files"]
                    owned.update(str(Path(target) / name) for name in state["files"] if name.endswith(suffixes))
            # Unarmed host jobs produce no units or membership manifests.
            if timers[host_timers].keys() & fleet_manifests:
                return "unknown"
            expected = {host_timers}
            for fleet, ctx in contexts.items():
                directory = str(ctx.paths.runtime_fleet / "timers")
                expected.add(directory)
                files = timers[directory]
                jobs = scheduled[fleet]
                prefix = ctx.fleet.service_prefix
                briefings = {f"{prefix}.briefing-{bot_id}-{slot}" for bot_id, bot in ctx.fleet.bots.items()
                             if bot.briefing for slot in bot.briefing.slots}
                independent = briefings.copy()
                if ctx.fleet.sweep_enabled():
                    independent.add(f"{prefix}.code-audit-sweep")
                if not independent <= jobs.keys():
                    return "unknown"
                manifests = {"BRIEFING_EXPECTED": briefings} if jobs else {}
                if ctx.fleet.system_defaults.enabled and ctx.fleet.system_defaults.timers:
                    # Only the frozen overrides prove enrollment. The reader's
                    # package can supply different inherited jobs and values.
                    declaration = yaml.safe_load(snapshot["fleets"][fleet]["fleet"].encode())["fleet"]
                    explicit = (declaration.get("defaults") or {}).get("jobs") or {}
                    excluded = set() if ctx.fleet.leaf_manager_bots() else LEAF_MANAGER_GATED_JOBS
                    if not jobs or any(f"{prefix}.{job}" in jobs for job in excluded):
                        return "unknown"
                    for job in explicit.keys() - excluded:
                        name, settings = f"{prefix}.{job}", explicit[job]
                        if name not in jobs or not isinstance(settings, dict):
                            return "unknown"
                        if "enroll" in settings and (type(settings["enroll"]) is not bool
                                                     or jobs[name] != settings["enroll"]):
                            return "unknown"
                    # An inherited default can share the sweep's basename.
                    # Without even a header we cannot prove its membership.
                    manifests["DORMANT"] = {name for name, enrolled in jobs.items() if not enrolled}
                elif jobs != dict.fromkeys(independent, True):
                    return "unknown"
                if files.keys() & fleet_manifests != manifests.keys():
                    return "unknown"
                for name, units in manifests.items():
                    digest = hashlib.sha256(_timers_manifest_text(name, units).encode()).hexdigest()
                    if files[name]["sha256"] != digest:
                        return "unknown"
                    if snapshot is candidate:
                        rendered.blob(digest)
            if timers.keys() != expected or rows.keys() != owned:
                return "unknown"
            if not rows and (contexts or timers[host_timers]):
                return "unknown"
        return "same" if before == after else "changed"
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, OverflowError, yaml.YAMLError):
        return "unknown"
