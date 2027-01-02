"""Read-only settings comparisons for #3444. No publication or update admission.

A caller must independently pin the generation. Neither a snapshot nor a
restored backup can supply that history. The trial compares merged fleet job
schedules before host slot placement, an external policy proof and the bot
model selectors seen by each renderer. Only live render contexts supply the
last category. A separate trial compares two whole rendered files per bot.
A match says nothing about the remaining settings.
"""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shlex
from typing import Literal

from . import agent_cli, config, local_files
from .active_config import _fingerprint, _validate_snapshot, snapshot_from_plan
from .composer import LEAF_MANAGER_GATED_JOBS, _claude_flags, _resolve_timer_schedule
from .config_plan import ConfigInputChanged, PlanError, RenderedConfiguration, _digest, _json, authored
from .context import Context
from .standalone.installation import Installation, InstallationError, checkout_revision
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


def _model_digest(contexts: dict[str, Context]) -> str | None:
    """Bind the renderer's --model selectors. Provider alias resolution stays outside the trial."""
    models = {}
    for fleet, context in contexts.items():
        if not context.fleet.bots:
            return None
        models[fleet] = {}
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
                    if not _literal_word(word):
                        return None
                    if word.partition("=")[0] == "--model":
                        selectors.append(flag)
            if len(selectors) != 1 or not selectors[0].startswith("--model "):
                return None
            model = selectors[0].removeprefix("--model ")
            if model == "default" or not is_known_model(model):
                return None
            models[fleet][name] = model
    return _digest(_json(models)) if models else None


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
    return _Projection(schedules_sha256, policy_sha256, _model_digest(contexts))


def _compare_evidence(before: _Projection, after: _Projection) -> dict[str, str]:
    def compare(left, right):
        if not _is_sha256(left) or not _is_sha256(right):
            return "unknown"
        return "same" if left == right else "changed"

    return {"schedules": compare(before.schedules_sha256, after.schedules_sha256),
            "policy": compare(before.policy_sha256, after.policy_sha256),
            "models": compare(before.models_sha256, after.models_sha256)}


_POLICY_CATEGORIES = ("instructions", "settings")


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
            if not bot or bot == ".." or Path(bot).name != bot:
                raise PlanError
            layout = agent_cli.for_bot(declaration)
            directory = context.paths.bot_runtime(bot)
            targets = layout.policy_files(context.paths, bot)
            if set(targets) != set(_POLICY_CATEGORIES) or not all(targets.values()):
                raise PlanError
            row = {}
            for category, paths in targets.items():
                row[category] = {}
                for path in paths:
                    # Consume each required target once, including separate
                    # hooks. A provider change invalidates the owner match.
                    state = outputs.pop(str(path))
                    if state["kind"] != "file":
                        raise PlanError
                    if rendered is not None:
                        rendered.blob(state["sha256"])
                    row[category][path] = state
            files[fleet, bot, directory, declaration.agent_cli] = row
    return files


def _compare_staged_policy(current: dict, rendered: RenderedConfiguration, *,
                           installation: Installation, current_fingerprint: str,
                           render_fingerprint: str) -> dict[str, str]:
    """Compare pinned rendered files only. This cannot establish effective policy or admit an update."""
    unknown = dict.fromkeys(_POLICY_CATEGORIES, "unknown")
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
        for category in _POLICY_CATEGORIES:
            changed = any(before[owner][category] != after[owner][category] for owner in before)
            result[category] = "changed" if changed else "same"
        return result
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError, OverflowError):
        return unknown


# Each renderer records its own effective choices in the existing render, while it
# still has the parser and resources that made them. Never reparse the previous
# declarations with new defaults to infer those choices.
_CATEGORIES = ("declarations", "owners", "launch", "schedules", "switches", "connectors", "inputs", "outputs")


def version_advice(revision):
    from .git_update import _first_upgrade_source

    if _first_upgrade_source(revision):
        return ("Keep the original publication and pending edits. Check host update status --full "
                "and use only the reviewed first-upgrade installer.")
    return ("To take this version as it is, run claudlobby host update apply. Edits that are not published yet "
            "go in before it, with claudlobby config apply.")


def compare_settings(before, after, *, require_same=False, revision=None, files=None):
    """Only complete proof in both revisions can establish equality.

    ``require_same`` lets the generated files differ: with every setting the same, only the later version's own texts
    can have changed them. ``files``: what changed of the computer's own files (`local_files.changes`), where both kept a
    fingerprint for each. It then stands for the one of them all, which a file that only one of them reads changes too.
    """
    def valid(proof):
        return isinstance(proof, dict) and set(proof) == set(_CATEGORIES)

    result = {}
    for key in _CATEGORIES:
        if not all(valid(side) and _is_sha256(side[key]) for side in (before, after)):
            result[key] = "unknown"
        else:
            result[key] = "same" if before[key] == after[key] else "changed"
    if files is not None and result["inputs"] != "unknown":
        result["inputs"] = "changed" if files else "same"
    if require_same:
        differences = [f"{key} {state}" for key, state in result.items()
                       if state != "same" and (key, state) != ("outputs", "changed")]
        if differences:
            raise ConfigInputChanged(f"cannot preserve published settings: {', '.join(differences)}. "
                                     + version_advice(revision))
    return result


def refused_inputs(basis, effects, root, account):
    """Why no version is taken because of the computer's own files, with the one way on, or None when they are as published.

    The second answer: whether nobody can say what changed. An earlier version kept one fingerprint for all these files.
    A file that only this version reads changes it too, and `config apply` there finds nothing to review, or can only
    decline. So this version asks about them itself, except on the way from a version that needs its own first upgrade.
    ``account`` is the `account_settings_digest` of this render."""
    from .git_update import _first_upgrade_source

    first = basis.get("revision")
    files = basis.get("local_files"), effects.get("local_files")
    if left_out := local_files.why_left_out(*files, root):
        if _first_upgrade_source(first):
            return f"{local_files.begins(account=False)} A team mount was left out. {version_advice(first)}", False
        return left_out, False
    found = local_files.changes(*files)
    if found is not None:
        return local_files.why_refused(found, root) if found else None, False
    if compare_settings(basis.get("settings"), effects.get("settings_proof"))["inputs"] != "changed":
        return None, False
    account_too = basis.get("account_settings") not in (None, account)
    if _first_upgrade_source(first):
        return f"{local_files.begins(account=account_too)} {version_advice(first)}", False
    return local_files.untold(account=account_too), True


def _proven(group, choices, rows, gaps):
    """A group's digest, or None when it has choices that nothing here can compare. Those are named in ``gaps`` (the
    render's `settings_gaps`): the bot, the setting, a digest of what is declared, and what the review says of it."""
    whole = _digest(_json(choices))
    if not rows:
        return whole
    gaps[group] = {"whole": whole, "rows": rows}
    return None


def named_proof(proof, gaps):
    """A proof in which a group with named gaps stands for all of its choices, those included. It tells whether an
    edit touched them. It never proves that another version reads them alike."""
    return {key: value or gaps.get(key, {}).get("whole") for key, value in (proof or {}).items()}


def _where(path, root):
    """A file as the review names it: from the data folder on, or whole where the team's folder is kept elsewhere."""
    path = Path(path)
    return str(path.relative_to(root) if path.is_relative_to(root) else path)


def open_settings(rendered, basis):
    """What a settings review cannot compare, each with whether the settings now in use have it already."""
    rows = []
    for group, found in rendered.effects.get("settings_gaps", {}).items():
        published = basis.get("gaps", {}).get(group, {}).get("rows", [])
        for row in found["rows"]:
            fleet, _, bot = row[0].partition("/")
            manifest = _where(rendered.effects["fleet_manifests"][fleet], rendered.data_root)
            rows.append({"fleet": fleet, "bot": bot, "setting": row[1], "file": manifest,
                         "state": "published" if row[:3] in [was[:3] for was in published] else "new", **row[3]})
    return rows


def _connector_digest(paths, manifests, gaps, known=(), own=None):
    """Ask the actual launcher about the staged entries without warming a copy.

    A fallback to PATH or a package manager cannot prove which copy will run.
    The composed manifest separately binds the fallback, wrapper and key names.
    A gap in ``known`` stays one: its copy can arrive after the review named it.
    ``own`` gives the file of each server that comes from a team's own library.
    """
    from . import mcp_direct
    from .mcp_grammar import grammar

    choices, rows = {}, []
    try:
        for owner, content in manifests:
            servers = json.loads(content, object_pairs_hook=unique_object)["mcpServers"]
            if not isinstance(servers, dict) or not all(isinstance(row, dict) for row in servers.values()):
                return None
            if not servers:
                continue
            launch = mcp_direct.launcher(paths)
            for name, entry, _ in launch.local_servers(servers):
                if (entry is None or entry.server != name
                        or servers[name]["command"] != str(paths.package.runtime_native / mcp_direct.LAUNCHER_FILENAME)):
                    return None
                choice = launch.resolve(entry.command, entry.args, paths.root, grammar(paths), entry.binary,
                                        as_of=entry.as_of)
                if choice.how != "pinned" or [owner, f"connector {name}"] in known:
                    declared = [entry.command, list(entry.args), entry.as_of, entry.binary]
                    says = {"copy_missing": True} if choice.how in launch.COPY_ROOTS and choice.reason in launch.WARM_FIXES else {}
                    if file := (own or {}).get((owner, name)):
                        says.update(own_program=True, file=file)
                    rows.append([owner, f"connector {name}", _digest(_json(declared)), says])
                    choices.setdefault(owner, {})[name] = declared
                    continue
                # Resolve the actual entry and interpreter, including a uv environment's Python link.
                origins = [str(Path(path).resolve(strict=True)) for path in choice.argv[:2] if Path(path).is_absolute()]
                if not origins:
                    return None
                choices.setdefault(owner, {})[name] = [choice.how, choice.spec, entry.as_of, origins]
        return _proven("connectors", choices, rows, gaps)
    except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError):
        return None


def _native_settings(raw):
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            raise ValueError("cannot verify native TOML settings") from None
    return tomllib.loads(raw.decode())


def _connector_manifests(effects, targets, content):
    """Recheck the same frozen native files at both preparation and approval."""
    for owner, paths in effects["bot_paths"].items():
        directory = Path(paths[0])
        project = directory / agent_cli.for_cli("codex").project_settings
        manifest = directory / ".mcp.json"
        if str(project) in targets:
            # Codex execution is restricted to bots without connectors. Never
            # substitute an empty Claude manifest for an unverified server.
            if str(manifest) in targets or _native_settings(content(project)).get("mcp_servers", {}) != {}:
                raise ValueError("unverified native connector selection")
        else:
            yield owner, content(manifest)


def verify_connector_selection(rendered, package):
    """Recheck after approval and before effects, from the exact staged manifests."""
    from .paths import Paths

    targets = {row.target: row for row in rendered.changes}
    files = _connector_manifests(rendered.effects, targets, lambda path: rendered.content(targets[str(path)]))
    reviewed, gaps = rendered.effects.get("settings_gaps", {}), {}
    known = [row[:2] for row in reviewed.get("connectors", {}).get("rows", [])]
    choice = named_proof({"connectors": _connector_digest(Paths(rendered.data_root, package=package), files, gaps, known)}, gaps)
    if (package.installation is None or package.installation.data_root != rendered.data_root
            or package.source_revision != rendered.revision or choice["connectors"] is None
            or choice["connectors"] != named_proof(rendered.effects.get("settings_proof"), reviewed).get("connectors")):
        raise ConfigInputChanged("connector launch selection changed or is unknown")


def _plain_word(word):
    return _literal_word(word) and not word.startswith("-")


def _launch_gaps(bot):
    """The settings of a bot whose effect on its start cannot be read here, each with its value."""
    return {key: value for key, value, unread in (
        ("agent_cli", bot.agent_cli, bot.agent_cli != "claude"),
        ("extra_flags", bot.extra_flags, bot.extra_flags not in ([], ["--verbose"])),
        ("model", bot.model, bot.model and (bot.model == "default" or not is_known_model(bot.model))),
        ("channels", bot.channels, not all(map(_plain_word, bot.channels)))) if unread}


def _launch_digest(contexts, content, gaps):
    """Bind the actual emitted selector words, rejecting ambiguous shell overrides and naming what cannot be read."""
    launches, rows = {}, []
    for context in contexts:
        for name, bot in context.fleet.bots.items():
            layout = agent_cli.for_bot(bot)
            if bot.agent_cli == "codex":
                directory = context.paths.bot_runtime(name)
                lines = content(directory / "bot.conf").decode().splitlines()
                if [line for line in lines if line.startswith("export CLAUDLOBBY_AGENT_CLI=")] != [
                        "export CLAUDLOBBY_AGENT_CLI=codex"]:
                    return None
                settings = _native_settings(content(directory / layout.project_settings))
                if (not bot.model or not bot.effort or settings.get("model") != bot.model
                        or settings.get("model_reasoning_effort") != bot.effort or bot.extra_flags):
                    return None
                launches[f"{context.fleet.name}/{name}"] = [
                    bot.agent_cli, layout.session_args(bot), bot.account, asdict(bot.tool_permissions),
                    [_digest(content(path)) for path in layout.policy_files(context.paths, name)["settings"]]]
                continue
            if ("CLAUDE_FLAGS" in bot.env or "CLAUDE_FLAGS" in bot.secret_files
                    or bot.effort and bot.effort not in KNOWN_EFFORTS
                    or bot.permission_mode and bot.permission_mode not in VALID_PERMISSION_MODES):
                return None
            flags, unread, who = _claude_flags(bot), _launch_gaps(bot), f"{context.fleet.name}/{name}"
            if unread:  # the review compares this bot's other settings one by one
                # An unknown name is one word. Anything else can carry flags to the bot's start.
                rows += [[who, setting, _digest(_json(value)),
                          {"can_change_start": True} if setting != "model" or not _plain_word(value) else {}]
                         for setting, value in unread.items()]
                launches[who] = [flags, unread]
                continue
            if any(not _literal_word(word) for flag in flags for word in flag.split(" ")):
                return None
            selectors = [flag.partition(" ")[0] for flag in flags]
            if (selectors.count("--model") != int(bool(bot.model))
                    or selectors.count("--effort") != int(bool(bot.effort))
                    or selectors.count("--permission-mode") + selectors.count("--dangerously-skip-permissions") != 1
                    or any("=" in selector or flag.count(" ") > 1 for selector, flag in zip(selectors, flags))):
                return None
            lines = content(context.paths.bot_runtime(name) / "bot.conf").decode().splitlines()
            if [line for line in lines if line.startswith("CLAUDE_FLAGS=")] != [
                    "CLAUDE_FLAGS=" + shlex.quote(" ".join(flags))]:
                return None
            launches[who] = [
                bot.agent_cli, flags, bot.account, bot.permissions, asdict(bot.tool_permissions),
                sorted(bot.env), bot.secret_files, bot.credential_sources, bot.git_credentials]
    return _proven("launch", launches, rows, gaps)


def account_after_start(state, content):
    """An account's settings as the next start of a bot leaves them, or None to compare them as they are.

    A new computer is published before its first bot starts, and that start would then count as somebody's edit. So a
    publication records the settings with our own answers in place, byte for byte. Anything else written there is a change.
    """
    try:
        held = json.loads(content) if content else {}
        after = {**held, **local_files.ANSWERS}
        if after == held:
            return None
        text = (json.dumps(after, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    except (ValueError, TypeError, RecursionError):
        return None  # no plain JSON object: a start mostly replaces such a file, and that is a change
    node = state["node"]
    linked = node["kind"] == "symlink"
    file = {"kind": "file", "mode": (node["content"] if linked else node).get("mode", 0o600), "sha256": _digest(text)}
    return {**state, "node": {**node, "content": file} if linked else file}


def _compared_state(rendered, path):
    """The state of one input that settings are compared by. Renders from before accounts_after_start hold none."""
    return rendered.effects.get("accounts_after_start", {}).get(path, rendered.inputs[path]["state"])


def account_settings_digest(rendered, package):
    """Bind each bot to its selected account and frozen policy, including older renders."""
    from .active_config import context_from_plan

    return account_digest(rendered, [context_from_plan(rendered, fleet, package=package) for fleet in rendered.fleets])


def account_files(contexts):
    """The private settings file selected by each bot."""
    return {f"{context.fleet.name}/{name}": os.path.abspath(
                agent_cli.for_bot(bot).account_settings(bot, context.fleet, context.paths))
            for context in contexts for name, bot in context.fleet.bots.items()}


def account_digest(rendered, contexts):
    accounts = {}
    for bot, path in account_files(contexts).items():
        if path not in rendered.inputs:
            raise PlanError("the selected account policy is not in the render")
        accounts[bot] = [path, {**rendered.inputs[path], "state": _compared_state(rendered, path)}]
    return _digest(_json(accounts))


def _outside(builder, package, declarations, contexts=()):
    """What a render finds outside its own package, whose files change with every version, or None when that can't be
    told."""
    root = Path(config.__file__).resolve().parents[1]
    if (package.system_yaml != root / "claudlobby/system.yaml" or package.library != root / "library"
            or package.templates != root / "templates" or package.native != root / "claudlobby/_runtime_scripts"):
        return None
    external = {}
    from .config_plan import channel_access_paths
    access = channel_access_paths(builder.effects)
    for path, observed in builder.inputs.items():
        if path in declarations:
            continue
        state = _compared_state(builder, path)
        if path in access:
            # access.json is both source and destination. Compare its actual preimage
            # separately, then retain the postimage for the next generation.
            if state["resolved"] != path:
                return None
            state = {"resolved": path, "node": builder.changes[path].after}
        if Path(path).is_relative_to(root):
            if state["resolved"] != path:
                return None
            continue
        external[path] = [observed["follow_links"], state]
    # File modes and the rest of each overlay must still match. Keep the
    # actual disk observations intact for check_inputs() before publication.
    for context in contexts:
        paths = context.paths
        if paths.published_resources:
            from copy import deepcopy
            entry = external[str(paths.overlay_library)]
            entry[1] = deepcopy(entry[1])
            for path, content in paths.published_resources.items():
                node = entry[1]["node"]
                for part in path.relative_to(paths.overlay_library).parts:
                    node = node["entries"][part]
                if node["kind"] != "file":
                    return None
                node["sha256"] = _digest(content)
    return external


def _input_digest(builder, package, declarations, contexts=()):
    """One digest of all that. Where a mount leads belongs to the computer too."""
    outside = _outside(builder, package, declarations, contexts)
    return None if outside is None else _digest(_json([outside, builder.effects.get("mount_sources", {})]))


def _mounts(builder, contexts):
    """Where each mount of a bot leads, by its link and the folder that the team's file names. None: this render leaves it
    out, or nobody can follow it."""
    placed = builder.effects.get("mount_sources", {})
    for context in contexts:
        for name, bot in context.fleet.bots.items():
            for mount, target in bot.mounts.items():
                link = str(context.paths.bot_runtime(name) / "mounts" / mount)
                staged = builder.changes[link].after if link in builder.changes else {}
                yield f"{link} -> {target}", placed.get(staged.get("target"))


def own_files(builder, contexts, package, accounts):
    """The same with a fingerprint for each file (`local_files`), or None without that digest. ``accounts``: what the settings
    file of each account holds, fingerprinted according to its runtime."""
    if not builder.effects["settings_proof"]["inputs"]:
        return None
    declarations = {item["path"] for pair in builder.effects["fleet_sources"].values() for item in pair.values()}
    # With another place of the host settings or another home folder, the files read there are other ones.
    leads = {**dict(_mounts(builder, contexts)), "the home folder": str(Path.home()),
             f"the place of the host settings ({config.HOST_OVERRIDE_ENV})":
             os.path.realpath(builder.effects["host_policy_path"])}
    voices = {os.path.abspath(place) for context in contexts for bot in context.fleet.bots.values() if bot.voice
              for place in context.paths.voice_places(bot.voice) if not place.is_relative_to(package.library)}
    return local_files.kept(_outside(builder, package, declarations, contexts), leads, accounts, account_files(contexts),
                            voices)


def _output_digest(builder, contexts, package, content):
    """Compare every generated file, tree member, mode and link, including unclassified rows."""
    effects = builder.effects
    settings_files = authored(effects)
    # The publication records a mount removal once. Later renders have no
    # row for that link, and _bot refuses any new cleanup in a software update.
    mounts = {Path(paths[0]) / "mounts" for paths in effects["bot_paths"].values()}
    outputs = {path: row.after for path, row in builder.changes.items()
               if row.after["kind"] != "directory" and path not in settings_files
               and not (row.after["kind"] == "absent" and Path(path).parent in mounts)}
    required = {builder.root / "runtime/_host/timers": "tree"}
    for context in contexts:
        paths = context.paths
        required[paths.runtime_fleet / "timers"] = "tree"
        for bot, spec in context.fleet.bots.items():
            directory = paths.bot_runtime(bot)
            for name in spec.mounts:
                link = str(directory / "mounts" / name)
                # One that is left out has no link, which can be compared as well: the publication has to say so.
                state = outputs.get(link)
                outputs[link] = dict(state, destination=effects["mount_sources"][state["target"]]) if state else {
                    "kind": "left out"}
            layout = agent_cli.for_bot(spec)
            for files in layout.policy_files(paths, bot).values():
                required.update(dict.fromkeys(files, "file"))
            required[directory / "bot.conf"] = "file"
            required[directory / "tools"] = required[directory / layout.skills] = "tree"
            if layout.claude_compat:
                required[directory / ".mcp.json"] = "file"
        path = paths.runtime / "composed.json"
        stamp = json.loads(content(path), object_pairs_hook=unique_object)
        if (stamp["schema"] != 1 or stamp["fleet"] != context.fleet.name
                or stamp["files"]["system.yaml"]["path"] != str(package.system_yaml)):
            return None
        # Compose time and Git attribution vary independently of any settings.
        # The package's system.yaml belongs to the checked revision, not to the host.
        del stamp["composed_at"], stamp["git"]
        system = stamp["files"]["system.yaml"]
        if not system["present"] or system["sha256"] != builder.inputs[str(package.system_yaml)]["state"]["node"]["sha256"]:
            return None
        system["path"] = "claudlobby/system.yaml"
        del system["sha256"]
        outputs[str(path)] = dict(outputs[str(path)], sha256=_digest(_json(stamp)))
    if any(outputs.get(str(path), {}).get("kind") != kind for path, kind in required.items()):
        return None
    return _digest(_json([outputs, effects["units"]]))


def settings_proof(builder, contexts, package, host_jobs, tier_order):
    """Private category digests bound by the render fingerprint. No environment values."""
    from .connectors import wired
    from .paths import Paths
    from .switches import SWITCHES

    effects = builder.effects
    sources = effects["fleet_sources"]
    declarations = {item["path"] for pair in sources.values() for item in pair.values()}

    def content(path):
        return builder.contents[builder.changes[str(path)].after["sha256"]]

    owners, jobs = {}, {}
    proof, gaps = dict.fromkeys(_CATEGORIES), {}
    try:
        for context in contexts:
            fleet = context.fleet
            owners[fleet.name] = [
                fleet.service_prefix, fleet.manager, fleet.accounts, asdict(fleet.plugins),
                {name: asdict(project) for name, project in fleet.projects.items()},
                {name: [bot.role, bot.manages, bot.reports_to, [asdict(item) for item in bot.projects]]
                 for name, bot in fleet.bots.items()}]
            jobs[fleet.name] = [context.merged_defaults.get("jobs"), fleet.sweep and asdict(fleet.sweep),
                                {name: asdict(bot.briefing) for name, bot in fleet.bots.items() if bot.briefing}]
        files = _connector_manifests(effects, builder.changes, content)
        rules = [(row.key, row.polarity, row.carrier, row.env, row.job, row.config) for row in SWITCHES]
        proof["declarations"] = _digest(_json(sources))
        proof["owners"] = _digest(_json([owners, effects["bot_paths"]]))
        proof["launch"] = _launch_digest(contexts, content, gaps)
        proof["schedules"] = _digest(_json([jobs, host_jobs, config.load_host_boot()]))
        proof["switches"] = _digest(_json([effects["switches"], rules, tier_order]))
        own = {(f"{context.fleet.name}/{name}", entry.output_name(instance)): _where(server.path, builder.root)
               for context in contexts for name, bot in context.fleet.bots.items()
               for entry, server in wired(context.paths, bot.connectors) if not server.shipped for instance in entry.instances}
        proof["connectors"] = _connector_digest(Paths(builder.root, package=package), files, gaps, own=own)
        proof["inputs"] = _input_digest(builder, package, declarations, contexts)
        proof["outputs"] = _output_digest(builder, contexts, package, content)
    except (ValueError, TypeError, LookupError, AttributeError, OverflowError):
        # An unsupported historical or authored configuration is never a basis
        # for automatic selection. Its ordinary validation contract is unchanged.
        pass
    if gaps:
        effects["settings_gaps"] = gaps
    return proof
