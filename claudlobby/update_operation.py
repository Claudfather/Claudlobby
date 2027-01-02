"""Bounded Git initialization/update, coordinated by one UpdateStore.

The stable runner owns process replacement and the exclusive maintenance fence.
This application-side owner prepares, saves/quiets, publishes and restores the
frozen consumer roster. Explicit initialization alone may create a new database;
existing database migrations remain outside this operation.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import platform
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager
from copy import copy
from dataclasses import replace
from itertools import groupby
from pathlib import Path

from .active_config import context_from_plan, read_current_config, snapshot_from_plan, publish_current_config
from .activation_identity import (read_registry_identity_bindings, identity_bindings_from_registry,
                                  preflight_registry_scan, registry_rows_behind, require_registered, scan_registry)
from .config_install import (apply_publication, check_publication_targets, look_before_publication, prepare_publication,
                             PublicationConflict, verify_authored_publication, verify_publication)
from .config_plan import AccountOverride, ConfigInputChanged, read_rendered
from .config_units import UnitDriftError
from .git_update import (MissionConflict, SourceChanged, UpdateError, _epoch, _git, _head, _reason, _said, _say, _sync, added_bot,
                         can_end, changed_words, failed_words, record_progress_wait, assert_conversion_retired,
                         lead_proven, lead_unit, left_running, record_coverage, stops_begun, this_run, unconsented_candidate,
                         undivided, untouched_update, waited_words)
from .standalone.installation import RuntimeInUse, _runtime_lock, install_launcher, install_updater
from .plane.db import db_file, connect_ro
from .runtime_versions import SQL_SCHEMA_VERSION
from .supervision_inventory import InventoryError, _catalog
from .standalone.supervision_runtime import RuntimeEvidenceError
from .turn_marks import still_starting
from .update_services import (
    bots_that_went_down, past_finishing,
    freeze_service_intent, bind_native_parking, consumer_scope, validate_candidate_consumers,
    quiesce_consumer, quiesce_together, quiet_look, mark_session_gone, session_gone, observe_quiet, restore_consumer,
    restore_together, check_delivery_recipient, native_state_matches,
    NoTelegramToken, WaitsAtFirstUse, added_is_down, service_is_back, STARTED_SINCE, ask_again, asks_first, boot_delay,
    unload_again,
)


def _operation(store, *phases):
    store._assert_locked()
    record = store.load()
    if record is None or (phases and record["phase"] not in phases):
        raise UpdateError("update operation is not in the required phase")
    if "candidate_config" not in record or "consumers" not in record:
        raise UpdateError("update application intent is incomplete; resume preparation")
    return record


def _schema(store, revision, *, initialize=False):
    """Read declared target version without importing candidate code."""
    source = _git(store.installation, "show", f"{revision}:claudlobby/runtime_versions.py").stdout
    try:
        tree = ast.parse(source)
        values = [ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                     and target.id == "SQL_SCHEMA_VERSION" for target in node.targets)]
    except (SyntaxError, ValueError, TypeError) as exc:
        raise UpdateError("candidate SQL schema declaration is unavailable") from exc
    if len(values) != 1 or type(values[0]) is not int:
        raise UpdateError("candidate SQL schema declaration is ambiguous")
    if values[0] != SQL_SCHEMA_VERSION:
        raise UpdateError("SQL schema change requires the canonical migration owner before this update")
    if initialize:
        return values[0]
    path = db_file(store.root)
    if not path.is_file() or path.is_symlink():
        raise UpdateError("existing Plane database is unavailable; update cannot initialize it")
    conn = connect_ro(path)
    try:
        actual = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    if values[0] != SQL_SCHEMA_VERSION or actual != SQL_SCHEMA_VERSION:
        raise UpdateError("SQL schema change requires the canonical migration owner before this update")
    return actual


def _initial_database(store, record):
    """An initialized final DB must be the inode this operation created, never a foreign DB."""
    progress = record.get("initialization", {}).get("database")
    if not isinstance(progress, dict) or progress.get("state") not in {"ready", "published"}:
        raise UpdateError("initialization found an unowned Plane database")
    path = db_file(store.root)
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
            or (info.st_dev, info.st_ino) != (progress["device"], progress["inode"])):
        raise UpdateError("initialization Plane database differs from its owned staged file")
    return progress


def _fresh_root(store, record=None, *, committed=False):
    """Reject adoption/recovery evidence, while preserving validated owner preparation."""
    from .plane.owner_source import authority_only_plane
    root = store.root
    state = root / "state"
    if root.resolve() != root or state.resolve() != state:
        raise UpdateError("initialization data root is redirected")
    config = state / "config.json"
    if os.path.lexists(config):
        if not committed or read_current_config(root, installation=store.installation) != record["candidate_config"]:
            raise UpdateError("initialization requires no existing active configuration")
    for name in ("selected-release.json", "restored-backup.json", "restored-backup", "activations", "migrations"):
        path = state / name
        if os.path.lexists(path):
            raise UpdateError("initialization refuses existing activation or recovery evidence")
    if not os.path.lexists(db_file(root)):
        authority_only_plane(root, allow_absent=True)
        if record and record.get("initialization", {}).get("database", {}).get("state") == "published":
            raise UpdateError("initialization owned Plane database disappeared")
        return
    if record is None:
        raise UpdateError("initialization requires no existing Plane database")
    _initial_database(store, record)
    directory = db_file(root).parent
    allowed = {"plane.db", "plane.db-wal", "plane.db-shm", "owner-access.db",
               "owner-access.db-wal", "owner-access.db-shm", "owner-access.db-journal"}
    if (directory.resolve() != directory or directory.stat().st_uid != os.getuid()
            or stat.S_IMODE(directory.stat().st_mode) != 0o700):
        raise UpdateError("initialization Plane storage changed")
    for path in directory.iterdir():
        info = path.lstat()
        if (path.name not in allowed or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise UpdateError("initialization refuses foreign Plane data or queues")
    if (directory / "owner-access.db").exists():
        from .plane.owner_access import OwnerAccess
        access = OwnerAccess(root)
        # Only a published DB proven above to belong to this same committing
        # initialization may retain already-retired first-owner preparation.
        resume_owner = (committed and record.get("initialize") is True
                        and record.get("phase") == "commit"
                        and record["initialization"]["database"]["state"] == "published")
        access.validate_storage(allow_retired_first_fleet=resume_owner)
        if resume_owner and not access.first_fleet_pending():
            from .plane.owner_source import inspect_source
            inspect_source(root)  # No re-attestation on an interrupted completion.


def conversion_baseline(store, package, *, require_authored=True):
    """Re-read only the exact original sealed evidence of this current operation."""
    from .update_conversion import read_sealed_baseline
    from .config_plan import path_state
    record = store.load()
    scope = record.get('conversion_scope') if record is not None else None
    if scope is None:
        raise UpdateError('sealed conversion has no original scope')
    retirement = record.get('conversion_selector')
    archived = None
    if retirement is not None:
        path = Path(retirement['path'])
        if path.exists() and not (store.state / 'selected-release.json').exists():
            archived = {key: retirement[key] for key in ('path', 'sha256')}
    baseline = read_sealed_baseline(store.root, package=package,
        expected_selection=scope['selection'], archived_selector=archived)
    if baseline.selector_sha256 != scope['selector_sha256'] or baseline.evidence != scope['evidence']:
        raise UpdateError('original sealed conversion evidence changed')
    if require_authored:
        authored = getattr(baseline, "authored_plan", None) or baseline.plan
        for sources in authored.effects['fleet_sources'].values():
            for item in sources.values():
                path = Path(item['path'])
                if path_state(path, source=True) != authored.inputs[str(path)]['state']:
                    raise UpdateError('authored configuration differs from the frozen sealed baseline; review it before conversion')
    return baseline


def _prepare_initial_unit_directory(directory, manager, directories):
    """Create only the account's own persistent placement, and only where the catalog confirms it."""
    if directory not in directories or (manager == "Darwin" and directory.is_dir()):
        return  # A Mac's folder that is already there keeps the rights that other programs gave it.
    import pwd

    uid = os.getuid()
    try:
        home = Path(pwd.getpwuid(uid).pw_dir)
    except KeyError as exc:
        raise UpdateError("initial native directory requires a registered local home") from exc
    # The shell's XDG setting can differ from the running manager's catalog.
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    # A new Mac account has no LaunchAgents folder until some program makes one.
    persistent = {"Linux": (home / ".config/systemd/user", config / "systemd/user"),
                  "Darwin": (home / "Library/LaunchAgents",)}
    if (home.anchor != "/" or home == Path("/") or directory not in persistent.get(manager, ())
            or not directory.is_relative_to(home) or ".." in directory.parts):
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    home_index = len(home.parts) - 1
    try:
        with ExitStack() as descriptors:
            parent = None
            for index, component in enumerate(directory.parts):
                try:
                    child = os.open(component, flags, dir_fd=parent)
                except FileNotFoundError:
                    if index <= home_index:
                        raise
                    try:
                        os.mkdir(component, mode=0o700, dir_fd=parent)
                    except FileExistsError:
                        pass  # A concurrent create must pass the same checks below.
                    else:
                        os.fsync(parent)
                    child = os.open(component, flags, dir_fd=parent)
                descriptors.callback(os.close, child)
                info = os.fstat(child)
                if index >= home_index and (info.st_uid != uid or info.st_mode & 0o022):
                    raise UpdateError("initial native directory requires an owned path without group or world write access")
                parent = child
    except OSError as exc:
        raise UpdateError("initial native directory could not be safely prepared") from exc


def _added_fleets(record, rendered, current, package):
    """The teams whose names this record registers: an addition's new ones, exactly its approved files and
    none that is committed, or the committed team that gains exactly the approved bot. That one runs the team only where the
    approved change names the bot that did, with its number."""
    bot = added_bot(record)
    if bot is not None:
        team = (context_from_plan(rendered, bot["fleet"], package=package).fleet
                if bot["fleet"] in rendered.fleets else None)
        known = (current["identities"] or {"fleets": {}})["fleets"].get(bot["fleet"], {"bots": {}})
        before = known["bots"]
        if (team is None or set(rendered.fleets) != set(current["fleets"]) or bot["name"] in before
                or set(team.bots) != {*before, bot["name"]}):
            raise UpdateError("only the approved new bot may join its team")
        led = (known.get("manager"), known.get("manager_uid"))
        if (team.manager, *led) != ((bot["name"], bot["was"], bot["was_uid"]) if "was" in bot else (led[0], *led)):
            raise UpdateError("the team's lead differs from the approved change")
        return [bot["fleet"]]
    manifests = record["addition_scope"]["manifests"]
    added = {name for name, path in rendered.effects["fleet_manifests"].items() if path in manifests}
    if len(added) != len(manifests) or added & set(current["fleets"]) or (
            set(rendered.fleets) != added | set(current["fleets"])):
        raise UpdateError("an addition brings only its own new teams beside the committed ones")
    return sorted(added)


def _the_one_that_leaves(rows, leaves):
    """``(rows, left)``: the services without that of the bot that an approved change takes off its team, and where it is, as
    the record keeps it. Nothing of this update stops or starts it: ``_settle`` proves that it is down."""
    if leaves is None:
        return rows, None
    row, = (row for row in rows if (row["declaration"]["scope"], row["declaration"]["fleet"], row["declaration"]["bot"]) == (
        "bot", *leaves))
    return [other for other in rows if other is not row], {
        "target": row["target"], "unit": Path(row["declaration"]["source"]).name, "bot_binding": row["bot_binding"]}


def _left_running(rows, edit, rendered, root, *, approved):
    """``(rows, stays)``: what this update stops, and the running bots that it leaves alone, as the record keeps them.

    The approval of a change of a team's settings, or of one bot less, named every bot that restarts for it. Here it is asked once more, before
    anything stops: a change that needs another one to restart is refused, for nobody was told of that. ``approved``: it
    was asked by an earlier run of this same update."""
    named = (edit or {}).get("restarts")
    if named is None:
        return rows, {}
    stays = {row["target"]: {"intent": row} for row in rows
             if row["bot_binding"] and row["disposition"] == "running" and row.get("kind") != "added"
             and _name(row) not in named}
    if stays and not approved:
        from .stays_up import that_restart
        if more := that_restart(rendered, root).intersection(_name(item["intent"]) for item in stays.values()):
            raise MissionConflict(f"the change needs {', '.join(sorted(more))} to restart too, which its approval doesn't say")
    return [row for row in rows if row["target"] not in stays], stays


def _check_selection(record, rendered, current, candidate):
    """An approval covers one purpose and one published generation."""
    from .config_evidence import compare_settings, version_advice
    from .local_files import changes

    intent, basis = record["update_intent"], record.get("publication_basis")
    if (rendered.effects.get("update_intent") != intent or not isinstance(basis, dict)
            or basis.get("publication") != current["fingerprint"]
            or basis.get("revision") != current["revision"] or record["before"] != current["revision"]
            or current["supervision"] != candidate["supervision"]):
        raise UpdateError("the update differs from its selected publication")
    if intent == "software":
        if (rendered.effects.get("published_review") != basis
                or rendered.effects["restart_notice"] is not basis["restart_notice"]
                or any(current[key] != candidate[key] for key in ("fleets", "identities"))
                or _enrolled(current["units"]) != _enrolled(candidate["units"])):
            raise UpdateError("a software update must keep the published settings and native enrollment. "
                              + version_advice(record["before"]))
        compare_settings(basis["settings"], rendered.effects.get("settings_proof"), require_same=True,
                         revision=record["before"],
                         files=changes(basis.get("local_files"), rendered.effects.get("local_files")))
    elif intent != "settings" or "published_review" in rendered.effects or rendered.revision != current["revision"]:
        raise UpdateError("a settings update must use this revision and the reviewed settings")
    check_publication_targets(rendered, current)


def _require_published_declarations(rendered, current):
    """`host update apply` takes in no edit of a team's own files. The updater counted them before Git fetched, so ask
    again of the files this preparation read, which are looked at once more before any stop."""
    def on_disk(source):
        node = rendered.inputs[source["path"]]["state"]["node"]
        while node["kind"] == "symlink":
            node = node["content"]
        return node.get("sha256", node["kind"])

    read = {name: {key: on_disk(source) for key, source in sources.items()}
            for name, sources in rendered.effects["fleet_sources"].items()}
    published = {name: {key: "absent" if team[key] is None else hashlib.sha256(team[key].encode()).hexdigest()
                        for key in ("fleet", "projects")} for name, team in current["fleets"].items()}
    if read != published:
        raise UpdateError("pending declarations: use claudlobby update or claudlobby config apply")


def _enrolled(units):
    """Which services and jobs a publication brings, without the text of their files, which is the version's own."""
    return [[unit[key] for key in ("source", "scope", "phase", "fleet", "bot", "enroll", "service", "platform")]
            for unit in units]


def _settings_review(record, current, candidate, rendered, rows, package):
    """Project only public choices. The declarations and generated files stay in the protected render."""
    from .active_config import snapshot_context
    from .composer import effective_permission_mode
    from .config_evidence import account_settings_digest, compare_settings, named_proof, open_settings
    from .config_install import change_effect, outputs_put_right
    from .known_values import KNOWN_EFFORTS, is_known_model
    from .local_files import changes as changed_files, for_review, why_left_out

    basis = record["publication_basis"]
    files = basis.get("local_files"), rendered.effects.get("local_files")
    if left_out := why_left_out(*files, rendered.data_root):
        raise UpdateError(left_out)
    found = changed_files(*files)
    comparison = compare_settings(basis["settings"], named_proof(rendered.effects["settings_proof"],
                                                                 rendered.effects.get("settings_gaps", {})), files=found)
    if unknown := [key for key, value in comparison.items() if value == "unknown"]:
        raise UpdateError("cannot verify all settings for review: " + ", ".join(unknown))
    categories = [k for k, value in comparison.items() if value == "changed"]
    gaps = open_settings(rendered, basis)
    review = {"gaps": gaps} if gaps else {}
    if found.moved if found is not None else basis.get("account_settings") != account_settings_digest(rendered, package):
        review["hold"] = "account_review_required"
        categories.append(review["hold"])
    elif found:
        review["local_files"] = for_review(found)
    if outputs := outputs_put_right(rendered, current):
        review["outputs"] = outputs
    if rendered.effects["restart_notice"] != basis["restart_notice"]:
        categories.append("restart_notice")
        after = rendered.effects["restart_notice"]
        review["restart_notice"] = dict(before=basis["restart_notice"], after=after,
                                        after_restore="enroll" if after else "remove")
    if current["fleets"].keys() != candidate["fleets"].keys() or current["identities"] != candidate["identities"]:
        raise UpdateError("use team and member setup for roster changes")
    changes, leads = [], {}
    for fleet, previous in sorted(current["fleets"].items()):
        old = snapshot_context(rendered.data_root, fleet, previous, bot=None, package=package).fleet
        new = context_from_plan(rendered, fleet, package=package).fleet
        leads[fleet] = old.manager
        if old.bots.keys() != new.bots.keys():
            raise UpdateError("use member setup for roster changes")
        for name, before in sorted(old.bots.items()):
            after = new.bots[name]
            public = {"model", "effort", "guardrails", "permissions", "tool_permissions",
                      "permission_mode", "dangerously_skip_permissions"}

            def show(key, left, right, *, count=False):
                if left != right:
                    if count:
                        left, right = len(left), len(right)
                    changes.append(dict(fleet=fleet, bot=name, setting=key, before=left, after=right))

            if any(bot.effort and bot.effort not in KNOWN_EFFORTS for bot in (before, after)):
                raise UpdateError("cannot verify effort for review")
            show("model", *("a name this version doesn't know" if bot.model and not is_known_model(bot.model) else bot.model
                            for bot in (before, after)))
            show("effort", before.effort, after.effort)
            show("permission_mode", effective_permission_mode(before) or "--dangerously-skip-permissions",
                 effective_permission_mode(after) or "--dangerously-skip-permissions")
            for key in ("guardrails", "permissions"):
                show(key, getattr(before, key), getattr(after, key), count=True)
            for key in ("allow", "deny"):
                show(key, getattr(before.tool_permissions, key), getattr(after.tool_permissions, key), count=True)
            if any(getattr(before, key) != getattr(after, key) for key in vars(before).keys() - public):
                changes.append(dict(fleet=fleet, bot=name, setting="private"))
        if previous != candidate["fleets"][fleet]:
            changes.append(dict(fleet=fleet, setting="declarations"))
    if any(r.get("switch") or r.get("kind") == "added" for r in rows):
        categories.append("enrollment")
    if not categories and not changes and any(
            Path(c.target).name != "composed.json" and c.after["kind"] != "directory"
            and change_effect(c) != "unchanged" for c in rendered.changes):
        categories.append("output_drift")
    services = [dict(unit=r["target"], state=r["disposition"], switch=r.get("switch"),
                     restore=_restore_turn(r)) for r in sorted(rows, key=lambda r: _stop_order(r["target"], r, leads))]
    return dict(changes=changes, categories=categories, services=services, **review)


def _check_connectors(store, record, rendered):
    """Read the selected release's launch rules without installing or warming its connectors."""
    from .config_evidence import verify_connector_selection
    from .git_update import _candidate_revision
    from .standalone.resources import get_resources

    source = store.work / ("candidate-" + record["request_id"])
    if record.get("candidate_source") != str(source) or source.resolve() != source:
        raise UpdateError("candidate source ownership changed")
    _candidate_revision(store, source)
    verify_connector_selection(rendered, get_resources(installation=store.installation, checkout=source, limit=None))


def _check_declarations(store, rendered):
    from .paths import unnamed_team_files

    if unnamed_team_files(store.root, rendered.effects["fleet_manifests"].values()):
        raise ConfigInputChanged("fleet declarations changed during review")


def prepare_operation(store, rendered, adapter, install_directory, interpreter, request_id, *, initialize=False):
    """Prepare immutable inputs/dependencies; explicit initialization writes no schema here."""
    store._assert_locked()
    if type(initialize) is not bool:
        raise UpdateError("initialize scope must be explicit boolean intent")
    existing = store.load()
    if existing is not None and existing["phase"] != "done":
        if ((existing["target"], existing["request_id"]) != (rendered.revision, request_id)
                or existing.get("finalized", True)
                and existing["config_fingerprint"] != rendered.fingerprint
                or "candidate_config" in existing and existing.get("initialize", False) != initialize):
            raise UpdateError("continue the existing frozen update operation")
        if existing["phase"] != "prepare":
            return _operation(store)
    elif initialize and existing is not None:
        raise UpdateError("initialization refuses prior update recovery evidence")
    # Finalized before and stopped short of its next phase: what is asked of the `.env` levels was
    # asked then, and no later change of a switch refuses what was approved (#3401).
    approved = existing is not None and existing["phase"] == "prepare" and existing.get("finalized", True)
    typed = existing is not None and existing["phase"] == "prepare" and "update_intent" in existing
    if typed and (initialize or any(existing.get(key) is not None for key in
                                   ("mission_edit", "addition_scope", "conversion_scope"))):
        raise UpdateError("an update cannot combine a settings choice with another operation")

    def check_inputs(*, final=False):
        try:
            rendered.check_inputs()
            if typed or existing and existing.get("awaiting_review"):
                from .config import host_override_path
                from .git_update import _held_switch_moved

                # The file walk excludes switches. The switch check only knows the held fleets.
                if final and not approved and _held_switch_moved(store, existing):
                    if existing.pop("awaiting_review", None):
                        store.save(existing)
                    if existing.get("mission_edit") is not None:
                        raise MissionConflict("a switch changed during review; preview the change again")
                    raise UpdateError("a switch changed during review; continue to render again")
                if os.path.abspath(host_override_path()) != rendered.effects.get("host_policy_path"):
                    raise UpdateError("select the original host policy in effects.host_policy_path or decline the render")
                if typed:
                    _check_connectors(store, existing, rendered)
                _check_declarations(store, rendered)
                if typed and final:
                    if read_current_config(store.root, installation=store.installation) != current:
                        raise ConfigInputChanged("the selected publication changed during preparation")
                    rendered.check_inputs()
        except ConfigInputChanged as exc:
            if existing and existing.pop("awaiting_review", None):
                store.save(existing)
            if isinstance(exc, AccountOverride) and typed and (approved or existing["update_intent"] == "software"):
                block_startup(store, str(exc))
            if not existing or not existing.get("mission_edit") or not unconsented_candidate(existing):
                raise
            raise MissionConflict(str(exc)) from exc

    check_inputs()
    baseline = conversion_baseline(store, adapter.package) if existing is not None and existing.get('conversion_scope') else None
    if baseline is not None and initialize:
        raise UpdateError('sealed conversion cannot initialize existing storage')
    addition = existing is not None and (existing.get("addition_scope") is not None or added_bot(existing) is not None)
    if initialize or addition:
        # A first install, a new team or a new bot: its identities do not exist yet. They are scanned at
        # publication (_initialize_identities); an empty roster has none. Until then the candidate
        # binds none, and the committed teams' are proven unchanged here and again there.
        if initialize:
            _fresh_root(store)
            current, added = None, rendered.fleets
        else:
            current = read_current_config(store.root, installation=store.installation)
            added = _added_fleets(existing, rendered, current, adapter.package)
            require_registered(rendered, current["identities"], package=adapter.package, added=added_bot(existing))
        preflight_registry_scan((context_from_plan(rendered, fleet, package=adapter.package)
                                 for fleet in added), approved=approved,
                                adding=None if initialize else "bot" if added_bot(existing) else "team")
        identities = None
    elif baseline is not None:
        current = None
        from .composer import account_dir
        for fleet, old in baseline.contexts.items():
            new = context_from_plan(rendered, fleet, package=adapter.package)
            if (old.paths.fleet_yaml != new.paths.fleet_yaml or old.fleet.service_prefix != new.fleet.service_prefix
                    or set(old.fleet.bots) != set(new.fleet.bots)
                    or any((old.fleet.bots[name].agent_cli, account_dir(old.fleet.bots[name], old.fleet))
                           != (new.fleet.bots[name].agent_cli, account_dir(new.fleet.bots[name], new.fleet))
                           for name in old.fleet.bots)):
                raise UpdateError("sealed conversion cannot change native session identity/account bindings")
        identities = read_registry_identity_bindings(rendered, package=adapter.package)
        if identities != baseline.identities:
            raise UpdateError('sealed conversion cannot change existing identities')
    else:
        current = read_current_config(store.root, installation=store.installation)
        if existing is not None and existing.get("require_clean"):
            _require_published_declarations(rendered, current)
        identities = read_registry_identity_bindings(rendered, package=adapter.package)
    manager, domain, directories, _, _ = _catalog(adapter.catalog())
    if manager != platform.system():
        raise UpdateError("native manager differs from current host")
    placement = {'manager': manager, 'domain': baseline.domain if baseline is not None else domain,
                 'directory': str(install_directory)}
    if baseline is not None and (baseline.manager != manager or baseline.domain != domain or baseline.install_directory != install_directory):
        raise UpdateError('sealed conversion cannot change native placement')
    if current is not None and current.get("supervision") not in (None, placement):
        raise UpdateError("native install directory differs from committed placement")
    candidate = snapshot_from_plan(rendered, store.installation, rendered.revision,
                                   identities=identities, supervision=placement)
    if typed:
        _check_selection(existing, rendered, current, candidate)
    # The check of a reviewed edit renders again from the levels as they are, so it is asked before approval too.
    edit = existing.get("mission_edit") if existing and not approved else None
    if edit and edit.get("kind") in {"projects", "settings", "bot", "lead", "off"}:
        if edit["kind"] == "projects":
            from .projects_edit import check_candidate
        elif edit["kind"] == "bot":
            from .bot_edit import check_candidate
        elif edit["kind"] == "lead":
            from .lead_edit import check_candidate
        elif edit["kind"] == "off":
            from .off_edit import check_candidate
        else:
            from .settings_edit import check_candidate
        try:
            check_candidate(current, candidate, rendered, edit, package=adapter.package,
                            candidate_source=existing.get("candidate_source"))
        except MissionConflict:
            # A re-render can see a changed switch before the final approval check.
            # Invalidate a stale hold even when this proof refuses the edit first.
            if existing.get("awaiting_review"):
                check_inputs(final=True)
            raise
    elif edit:
        from .mission_edit import check_candidate
        check_candidate(current, candidate, rendered, edit)
    changes = (existing or {}).get("mission_edit") or {}
    leaves = (changes["fleet"], changes["bot"]) if changes.get("kind") == "off" else None
    validate_candidate_consumers(current, candidate, platform.system(), baseline=baseline, leaves=leaves)
    if not addition and current is not None:
        from .lead_edit import identities_with
        from .off_edit import identities_without
        # The approved change of a team's bots is in the record also once its candidate was checked.
        if (identities_with if leaves is None else identities_without)(current["identities"], changes) != candidate["identities"]:
            raise UpdateError("identity changes require an explicit configuration scope")
    schema = _schema(store, rendered.revision, initialize=True) if initialize else _schema(store, rendered.revision)
    previous = current["fingerprint"] if current is not None else None
    if existing is not None and existing["phase"] == "prepare" and "consumers" in existing:
        record = existing
        if record["candidate_config"] != candidate or record["previous_config"] != previous:
            raise UpdateError("prepared effective configuration changed")
    else:
        if initialize:
            _prepare_initial_unit_directory(install_directory, manager, directories)
        try:
            rows = freeze_service_intent(current, adapter, install_directory,
                                         candidate_snapshot=candidate, rendered=rendered, baseline=baseline,
                                         leaves=leaves)
        except UnitDriftError as exc:
            # Each drifted unit, and whether this candidate keeps it (#2945).
            raise exc.against(candidate, platform.system()) from exc
        frozen_scope = None
        if existing is not None and existing["phase"] == "prepare" and existing.get("finalized", True):
            frozen_scope = existing["scope"]
        rows = bind_native_parking(rows, request_id, frozen_scope=frozen_scope)
        review = {}
        if typed and (existing["update_intent"] == "settings" or "promotion" in existing):
            review["review_activity"] = _review_schedules(existing, rows)
        rows, left = _the_one_that_leaves(rows, leaves)
        rows, stays = _left_running(rows, existing.get("mission_edit") if existing else None, rendered, store.root,
                                    approved=approved)
        scope = consumer_scope(rows)
        if typed and existing["update_intent"] == "software" and any(
                row.get("kind") == "added" or row.get("switch") for row in rows):
            raise UpdateError("a software update cannot change native enrollment")
        if typed or existing and existing.get("awaiting_review"):
            # The held request already owns its target. Check the inputs again after the inventory.
            if existing.get("update_intent") == "settings":
                review["settings_review"] = _settings_review(existing, current, candidate, rendered, rows, adapter.package)
            record = store.finalize_prepare(config_fingerprint=rendered.fingerprint, scope=scope,
                                            check_review_inputs=check_inputs, **review)
        else:
            record = store.prepare(rendered.revision, config_fingerprint=rendered.fingerprint,
                                   scope=scope, request_id=request_id)
        record.pop("review_activity", None)  # The verified observations now live in consumers.
        record.update(candidate_config=candidate, previous_config=previous, initialize=initialize,
                      sql_schema=schema, consumers={row["target"]: {"intent": row} for row in rows},
                      **({"stays": stays} if stays else {}), **({"leaves": left} if left else {}))
        store.save(record)
    # finalize_prepare has already held any settings or canary review. A preview
    # never reaches this point. Check before fencing scheduled work.
    if not initialize and baseline is None:
        refuse_startup_prompt(store, rendered, record, adapter)
    prepare_publication(rendered, store)
    store.prepare_dependencies(interpreter=interpreter)
    record = store.load()
    record_coverage(record, "fenced")
    # Only an absent enrollment with a verified, unchanged stop may be
    # excluded from watchdog coverage. Never change the consented roster.
    from .stop_record import stop_evidence
    stops = {}
    for key, item in record["consumers"].items():
        intent = item["intent"]
        if intent.get("bot_binding") and not intent.get("installed"):
            state, witness = stop_evidence(Path(intent["bot_binding"][0]))
            if state == "recorded":
                stops[key] = list(witness)
    if stops:
        record["coverage"]["stops"] = stops
    record["phase"] = "quiesce"
    # The parent can be interrupted just after this write. Once quiescence
    # begins it will never enter prepare again to clear a prior refusal.
    if (record.get("stage_error") or {}).get("stage") == "prepare":
        del record["stage_error"]
    store.save(record)
    return record


def _stop_order(key, row, managers):
    declaration = row.get("declaration") or {}
    lead = managers.get(declaration.get("fleet")) == declaration.get("bot")
    return (0 if _schedule(row) else 1 if row["scheduled"] else 2 if row["bot_binding"] else
            5 if _recorder(row) else 4 if _owner(row) else 3, not lead, key)


def _restore_turn(row):
    if row.get("switch") == "off":  # after all running units, timer before its service
        return 5 if row["target"].endswith(".timer") else 6
    return (_TIMERS if _schedule(row) else _BOTS if row["bot_binding"] else 0 if _recorder(row)
            else 1 if _owner(row) else _JOBS)


def _schedule(row):
    return row["target"].endswith(".timer") or row["manager"] == "Darwin" and row["scheduled"]


def _recorder(row):
    return row["phase"] == "ingest"


def _owner(row):
    """The host's owner service, the server behind the workspace chat: an ordering hint, never an authority.

    It stops last before the recorder and starts first after it, so the chat is away only while the
    cutover needs it away.
    """
    declaration = row.get("declaration") or {}
    return (row["phase"] == "producers" and not row["bot_binding"] and not row["scheduled"]
            and declaration.get("scope") == "host" and declaration.get("fleet") is None
            and declaration.get("service") is None
            and Path(str(declaration.get("source", ""))).stem.endswith("-plane-owner"))


def _checkpoint(store, key, adapter, give_way=None):
    from .bot_operations import save_planned_checkpoint
    record = store.load()
    progress = record["consumers"][key]
    row = progress["intent"]
    # A persisted save is not proof that a still-running bot did no later work.
    # Re-enter the shared owner before an unattempted stop: observe the same
    # process-bound native session without sending a model request.
    if progress.get("checkpoint_operation") is None:
        progress["checkpoint_operation"] = record["request_id"]
        store.save(record)
    elif progress.get("checkpoint_state") == "waiting_for_native_idle":
        progress.pop("checkpoint_state", None)
        record_progress_wait(record)
        store.save(record)
    directory, label, tmpdir = row["bot_binding"]
    busy_since = None

    def on_busy(started_at, started, limit_s):
        nonlocal busy_since
        busy_since = started
        progress["checkpoint_state"] = "waiting_for_native_idle"
        record_progress_wait(record, "native_idle", unit=key, limit=limit_s,
                             started={"at": started_at, "monotonic": started})
        store.save(record)

    def times(record):
        """The bot's own times on this record, with what this pass has waited for it: a wait that ran out counts too."""
        noted = record["consumers"][key].setdefault("times", {})
        if busy_since is not None:
            noted["waited_s"] = noted.get("waited_s", 0) + round(time.monotonic() - busy_since)
        return noted

    options = {}
    if record.get("conversion_scope") is not None:
        from .active_config import context_from_plan
        baseline = conversion_baseline(store, adapter.package)
        declaration = row["declaration"]
        options["context"] = context_from_plan(baseline.plan, declaration["fleet"],
                                               bot=declaration["bot"], package=adapter.package)
    try:
        proof = save_planned_checkpoint(Path(directory), label, tmpdir, adapter,
                                        operation_id=progress["checkpoint_operation"], on_busy=on_busy,
                                        give_way=give_way, **options)
    except (OSError, ValueError, RuntimeError):
        if busy_since is not None:
            try:
                record = store.load()
                times(record)
                store.save(record)
            except Exception as exc:  # why the wait ended still stands
                _say(f"claudlobby update: the wait for {key} was not recorded: {type(exc).__name__}")
        raise
    # Interrupted observation resumes the same operation without model sends.
    record = store.load()
    record["consumers"][key]["checkpoint"] = proof
    record["consumers"][key]["checkpoint_state"] = "native_session_verified"
    times(record)
    record_progress_wait(record)
    store.save(record)


def _note_stopped(store, key):
    """When a bot was down. A stop that was cut off goes on in the next pass, so the first time of both ends stays."""
    record = store.load()
    times = record["consumers"][key].get("times", {})
    if "stopping" in times and "stopped" not in times:
        times["stopped"] = _epoch()
        store.save(record)


def _note_start(progress, before, starting, ready):
    """When this update started a bot that it had stopped, and when that one was ready. Right before a start the bot
    gets a new readiness fence. A try without one only looked at an earlier start, or left the bot to somebody else, and
    can't tell since when the bot is back."""
    if "stopping" in progress.get("times", {}) and progress.get("readiness") != before.get("readiness"):
        progress["times"].update(starting=starting, ready=ready)


def check_conversion_before_retirement(store, adapter):
    """Read-only last check while the old selector and both legacy EX locks remain."""
    record = _operation(store, "quiesce")
    baseline = conversion_baseline(store, adapter.package)
    rendered = read_rendered(store.root, record["config_fingerprint"])
    rendered.check_inputs()
    rows = freeze_service_intent(None, adapter, Path(record["native_install_directory"]),
                                 candidate_snapshot=record["candidate_config"], rendered=rendered, baseline=baseline)
    _verify_native_scope(record, rows, "sealed conversion native intent changed since preview; original selector retained")


# systemd appends the last invocation to ExecStart. A timer tick can change
# this suffix during the idle wait without changing the approved command.
_LAST_RUN = re.compile(
    r" ; start_time=\[[^\]\n]*\] ; stop_time=\[[^\]\n]*\] ; pid=\d+ ; code=[\w()]+ ; status=[\w/+-]+ \}\Z")


def _scheduled_command(value):
    return _LAST_RUN.sub(" ; [last invocation omitted] }", value)


def _review_schedules(record, rows):
    """Keep the first real observation across a review, as during the idle wait."""
    activity = {}
    previous = record.get("review_activity") or {}
    for row in rows:
        if not row["scheduled"] or not row.get("saved_native"):
            continue  # New services have only absence evidence.
        saved = previous.get(row["target"], row["saved_native"])
        if not native_state_matches(dict(row, saved_native=saved), row["saved_native"]):
            continue  # Enrollment drift must change the digest.
        activity[row["target"]] = row["saved_native"] = saved
        if row["manager"] == "Darwin":
            row["restore_native"] = saved
        row["properties"] = [
            (key, saved.split()[2] if key == "ActiveState" else
             _scheduled_command(value) if key == "ExecStart" and row["manager"] == "Linux" else value)
            for key, value in row["properties"]]
    return activity


def _verify_native_scope(record, rows, refusal):
    # Scheduled one-shots can finish while legacy EX drains. Use exactly the
    # stop owner's state rule, then compare every other binding byte unchanged.
    from copy import deepcopy
    changed = ConfigInputChanged if "update_intent" in record else UpdateError
    rows = deepcopy(rows)
    for row in rows:
        original = record["consumers"].get(row["target"], {}).get("intent")
        if (original is not None and original.get("scheduled") and row.get("scheduled")
                and original.get("saved_native") and row.get("saved_native")):
            if not native_state_matches(original, row["saved_native"]):
                raise changed(refusal)
            row["saved_native"] = original["saved_native"]
            row["restore_native"] = original["restore_native"]
            previous = dict(original["properties"])
            row["properties"] = list(row["properties"])
            for index, (key, value) in enumerate(row["properties"]):
                if key == "ActiveState" or (
                        key == "ExecStart" and row.get("manager") == "Linux" and "update_intent" in record
                        and key in previous and _scheduled_command(previous[key]) == _scheduled_command(value)):
                    row["properties"][index] = (key, previous[key])
    rows = bind_native_parking(rows, record["request_id"], frozen_scope=record["scope"])
    if consumer_scope(rows) != record["scope"] or (
            "update_intent" in record and [row["target"] for row in rows] != record["service_order"]):
        raise changed(refusal)


def verify_prepared_update(store, adapter):
    """Recheck the frozen choice before dispatch and again after the common idle wait."""
    try:
        _verify_prepared_update(store, adapter)
    except (ConfigInputChanged, UnitDriftError, PublicationConflict, SourceChanged) as exc:
        from .git_update import _note_closing, _STARTUP_BLOCKED
        record = store.load()
        if record.get("update_intent") and untouched_update(record, dispatched="job_dispatch" in record):
            if isinstance(exc, AccountOverride):
                if "job_dispatch" in record:
                    _give_up(store, adapter, startup=str(exc))
                _note_closing(store, record, f"{_STARTUP_BLOCKED} {exc}", refused=True)
                block_startup(store, str(exc))
            _note_closing(store, record, "Reviewed inputs changed before stopping services.", refused=True)
        raise


def _verify_prepared_update(store, adapter):
    record = _operation(store, "quiesce")
    if "update_intent" not in record:
        return
    rendered = read_rendered(store.root, record["config_fingerprint"])
    current = read_current_config(store.root, installation=store.installation, revision=record["before"])
    candidate, placement = record["candidate_config"], current["supervision"]
    _check_selection(record, rendered, current, candidate)
    if not stops_begun(record):
        manager, domain, *_ = _catalog(adapter.catalog())
        if (manager, domain) != (placement["manager"], placement["domain"]):
            raise ConfigInputChanged("native manager differs from the reviewed placement")
        rows = freeze_service_intent(current, adapter, Path(placement["directory"]),
                                     candidate_snapshot=candidate, rendered=rendered)
        _verify_native_scope(record, rows, "native service intent changed since approval")
    if read_registry_identity_bindings(rendered, package=adapter.package) != candidate["identities"]:
        raise ConfigInputChanged("registered identities changed since approval")
    store.verify_dependencies()
    _check_connectors(store, record, rendered)
    verify_publication(rendered, store, applied=False)
    if not stops_begun(record):
        from .standalone.update_job import observe_restart_notice
        enrolled = observe_restart_notice(store.installation, adapter, Path(placement["directory"]))
        if enrolled is not record["publication_basis"]["restart_notice"]:
            raise ConfigInputChanged("restart notice enrollment changed since review")
        # A pending launch or idle wait can outlast the original source receipt.
        from .git_update import _source_receipt
        _source_receipt(store.installation, expected=record["source_receipt"])
        _check_declarations(store, rendered)
        rendered.check_inputs()
        if untouched_update(record):
            from .git_update import _check_dispatch_decision
            _check_dispatch_decision(store, record)


def _fleet_names(record):
    return {(item["intent"].get("declaration") or {}).get("fleet")
            for item in [*record["consumers"].values(), *record.get("stays", {}).values()]
            if item["intent"]["bot_binding"]} - {None}


def _fleets(root, record, package):
    """Each fleet with a bot in this update, one that it leaves running among them, as the active configuration reads it."""
    from .active_config import resolve_active_context
    managers = {}
    for fleet in _fleet_names(record):
        try:
            managers[fleet] = resolve_active_context(root=root, fleet=fleet, package=package)
        except Exception:  # An unreadable fleet keeps the plain order; nothing else changes.
            pass
    return managers


def _restarting_units(record):
    """The bots this update stops to bring back: those running now, not ones it adds or retires."""
    return [key for key, item in sorted(record["consumers"].items())
            if item["intent"]["bot_binding"] and item["intent"].get("kind") != "added"
            and item["intent"]["disposition"] == "running"]


def _restarting(record):
    return [Path(record["consumers"][key]["intent"]["bot_binding"][0]) for key in _restarting_units(record)]


def _startup_problems(rendered, adapter, selected=None):
    """Use the launch selectors being published, with the bots' final working directories."""
    from . import env_tiers
    from .first_use import restart_problem
    from .paths import Paths

    profiles, problems, teams = {}, {}, {}
    changes = {change.target: change for change in rendered.changes}
    for name, paths in rendered.effects["bot_paths"].items():
        directory = Path(paths[0])
        if selected is not None and directory not in selected:
            continue
        conf = rendered.content(changes[str(directory / "bot.conf")]).decode()
        levels = ()
        # Typed restores already check all launch overrides. Named apply needs
        # the same account check here, including on the far side of a wait.
        if "restore_levels" not in rendered.effects:
            team = name.split("/", 1)[0]
            if team not in teams:
                root = rendered.data_root
                folder = Path(rendered.effects["fleet_manifests"][team]).parent
                scope = Paths(root, package=adapter.package, fleet_dir=None if folder == root else folder)
                try:
                    teams[team] = [tier.path for tier in env_tiers.read_tiers(scope, fleet_name=team) if tier.exists]
                except env_tiers.ResolverUnavailable:
                    teams[team] = None
            if teams[team] is None:
                problems[directory] = f"{name}: Cannot verify Claude's account. Check the launch environment."
                continue
            levels = (*teams[team], directory / ".env")
        if why := restart_problem(directory, conf, profiles, levels=levels):
            problems[directory] = f"{name}: {why}"
    return problems


def block_startup(store, reason):
    """Before dispatch, there is no worker to report a refusal. Send one notice here."""
    from .git_update import _STARTUP_BLOCKED, _notify

    message = f"{_STARTUP_BLOCKED} {reason}"
    _notify(store, "Claude needs attention", lambda _: f"FLEET ALERT: {message}")
    raise UpdateError(message)


def refuse_startup_prompt(store, rendered, record, adapter, *, incoming=False):
    if incoming:
        # The installed coordinator can predate this guard. It runs the target's
        # render but its own prepare and quiesce. Only inventory on a possible refusal.
        problems = _startup_problems(rendered, adapter)
        if not problems:
            return
        current = read_current_config(store.root, installation=store.installation)
        rows = freeze_service_intent(current, adapter, Path(current["supervision"]["directory"]))
        running = {Path(row["bot_binding"][0]) for row in rows
                   if row["bot_binding"] and row["disposition"] == "running"}
        reason = next((why for path, why in problems.items() if path in running), None)
    else:
        running = set(_restarting(record))
        reason = next(iter(_startup_problems(rendered, adapter, running).values()), None) if running else None
    if reason:
        block_startup(store, reason)


def _restarts_of(record, fleet):
    """The bots of this team that restart, by name, when an update leaves some of the computer's bots running; None for
    the whole team."""
    if not record.get("stays"):
        return None
    rows = [record["consumers"][key]["intent"]["declaration"] for key in _restarting_units(record)]
    bots = [row["bot"] for row in rows if row["fleet"] == fleet]
    return bots if not bots or any(name.startswith(fleet + "/") for name in left_running(record)) else None


def _mark_restarting(record):
    from .planned_restart import marker_path, write_marker
    from .stop_record import read_line
    from .planned_restart import restart_reason
    reason = restart_reason(record)
    for bot_dir in _restarting(record):
        try:
            # Written once per update: a repeated quiesce keeps the time the restart began.
            if (read_line(marker_path(bot_dir)) or {}).get("request_id") != record["request_id"]:
                write_marker(bot_dir, request_id=record["request_id"], reason=reason)
        except (OSError, ValueError) as exc:
            # The update goes on: this bot's absence then reads as before, an ordinary failure.
            print(f"planned-restart: a bot's marker was not written ({type(exc).__name__})",
                  file=sys.stderr, flush=True)


def _delivery_pending(store, record):
    """A plain restart has no held sends to protect, even when one unit is down."""
    from .planned_restart import held
    return not record.get("restarted_notified") and (
        "restart_drain" in record or "restart_notices" in record or bool(held(store.root, strict=True)))


def _clear_restart_markers(root, record):
    from .planned_restart import active, clear_marker
    for bot_dir in _restarting(record):
        try:
            clear_marker(bot_dir)
        except OSError:
            # Only a marker still accepting held sends can race the final queue read.
            if active(bot_dir, root) is not None:
                raise


def _resume_restarted(store, record, package):
    """Persist the counts from a held drain before removing the copies."""
    from .planned_restart import deliver_held, lead_notice, remove_consumed, restart_reason
    contexts = _fleets(store.root, record, package)
    notices = record.get("restart_notices")
    if notices is None:
        notices, report, fleets = {}, {}, set(contexts)
        if "restart_drain" in record:
            report = deliver_held(store.root, package, record["restart_drain"], lambda: store.save(record))
            # Include a sender that stayed up but cannot be resolved until continuation.
            fleets.update(_fleet_names(record))
            record["restart_notices"] = notices
        for fleet in fleets:
            outcome = report.get(fleet, {"delivered": [], "undelivered": []})
            bots, down = _restarts_of(record, fleet), " ".join(failed_words(record, team=fleet))
            if bots == [] and not down and not outcome["undelivered"]:
                continue
            notices[fleet] = {
                "delivered": len(outcome["delivered"]), "undelivered": len(outcome["undelivered"]), "status": "pending"}
        if "restart_drain" in record:
            store.save(record)
    if "restart_drain" in record:
        if record["restart_drain"]:
            remove_consumed(store.root, record["restart_drain"])
        del record["restart_drain"]
    for fleet, notice in sorted(notices.items()):
        if notice["status"] != "pending":
            continue
        if fleet not in contexts:
            raise UpdateError("pending restart notice requires its original fleet")
        context = contexts[fleet]
        message = lead_notice(notice["delivered"], notice["undelivered"], reason=restart_reason(record),
                              down=" ".join(failed_words(record, team=fleet)), bots=_restarts_of(record, fleet),
                              lead=context.fleet.manager)
        if (led := _led_from_now(record)) and led["fleet"] == fleet:
            message = f"{_new_lead(store, record, led, context.fleet)} {message}"
        # Reserve before sending. A crash here cannot authorize another automatic send.
        notice.update(message=message, status="unknown")
        if "restart_notices" in record:
            store.save(record)
        try:
            notice["status"] = _notify_lead(context, package, message, record["request_id"])
        except Exception as exc:
            print(f"held-messages: lead notice outcome unknown ({type(exc).__name__})", file=sys.stderr, flush=True)
    _tell_the_one_that_led(store, record, package, contexts)


def _led_from_now(record):
    """``{"fleet", "lead", "was", "joined"}`` of the team that this update gives another lead: one of its bots, or one that
    ``joined`` with it. None for any other update."""
    edit = record.get("mission_edit") or {}
    joined = edit.get("kind") == "bot"
    if not joined and edit.get("kind") != "lead" or "was" not in edit:
        return None
    return {"fleet": edit["fleet"], "lead": edit["name" if joined else "lead"], "was": edit["was"], "joined": joined}


def _new_lead(store, record, led, fleet):
    """What the bot that leads from now on reads first: that it does, and how much work is open. ``led`` is
    ``_led_from_now``, ``fleet`` its team as declared. Without the record of the work, only the first."""
    from .lead_edit import open_work
    from .planned_restart import called, first_lead, new_lead
    says = first_lead if led["joined"] else new_lead
    was = led["was"]
    try:
        team = record["candidate_config"]["identities"]["fleets"][led["fleet"]]
        with closing(connect_ro(db_file(store.root))) as conn:
            work = open_work(conn, team["fleet_uid"], team["bots"][led["lead"]], team["bots"][was])
        return says(was, work, called(fleet, was))
    except Exception as exc:
        print(f"held-messages: the open work was not read ({type(exc).__name__})", file=sys.stderr, flush=True)
        return says(was, None)


def _tell_the_one_that_led(store, record, package, contexts):
    """One line to the bot that led a team until this update, if it restarted: its old conversation says that it leads."""
    from .planned_restart import called, led_until_now, worked_alone
    led = _led_from_now(record)
    if led is None:
        return
    restarted = [record["consumers"][key]["intent"].get("declaration") or {} for key in _restarting_units(record)]
    if (led["fleet"], led["was"]) not in {(row.get("fleet"), row.get("bot")) for row in restarted}:
        return
    # A lead change sends two separate notices. Reserve the former lead independently.
    notice = record.get("restart_notices", {}).get(led["fleet"])
    if notice is not None:
        if "former_lead_status" in notice:
            return
        if led["fleet"] not in contexts:
            raise UpdateError("pending former lead notice requires its original fleet")
        notice["former_lead_status"] = "unknown"
        store.save(record)
    try:
        context = contexts[led["fleet"]]
        team = copy(context.fleet)
        team.manager = led["was"]  # a line of this kind goes to the bot that the team's configuration names
        says = worked_alone if led["joined"] else led_until_now
        line = says(led["lead"], called(context.fleet, led["lead"]))
        status = _notify_lead(replace(context, fleet=team), package, line, record["request_id"])
        if notice is not None:
            notice["former_lead_status"] = status
    except Exception as exc:
        print(f"held-messages: the notice to the earlier lead was not sent ({type(exc).__name__})", file=sys.stderr, flush=True)


def _notify_lead(context, package, notice, request_id, event="team_restarted"):
    """The manager's pane only: the owner's phone does not hear about a routine restart."""
    from datetime import datetime, timezone
    from .env_tiers import resolve
    from .message_context import _transport
    from .recording_alerts import _TIER_KEYS, send_fleet_notification
    manager = context.fleet.manager
    tiers = resolve(context.paths, bot_name=manager, fleet_name=context.fleet.name)
    outcome = send_fleet_notification(context, package, _transport(context, manager), message=notice,
                                      event=event, request_id=request_id, at=datetime.now(timezone.utc),
                                      trusted_tiers={key: tiers[key].value for key in _TIER_KEYS if key in tiers},
                                      channels=("manager",))
    return outcome.manager.status


def note_changed_input(store, adapter):
    """Keep on the record which file changed since the update was prepared, or that none did; returns the
    error that says so, or None."""
    record, error = store.load(), None
    try:
        read_rendered(store.root, record["config_fingerprint"]).check_inputs()
    except ConfigInputChanged as exc:
        error = exc
    note = None
    if error is not None and error.path is not None:
        if record.get("mission_edit") is not None:
            note = _may_close(store, record, adapter)
        else:  # a bot that went down meanwhile is started again only by this update: a new one would take it as stopped
            down = bots_that_went_down(record, adapter)
            note = {"down": down, "can_close": not down and can_end(store, record)}
        note["path"] = str(error.path)
    if record.get("changed_input") != note:
        record["changed_input"] = note
        store.save(record)
    return error


def look_again(store, adapter):
    """What holds now for an update that touched nothing and whose job has ended. An answer that its job kept can be
    old: when the computer went down since, so did the bots."""
    record = store.load()
    out, edits = record.get("waited_out"), record.get("mission_edit") is not None
    if out or edits:
        now = _may_close(store, record, adapter)
        if out:
            record["waited_out"] = {**out, **now}
        if edits:  # whatever ended its run
            record["looked"] = now
        store.save(record)
        if now["can_close"]:
            return  # it is closed now, whatever the files say
    note_changed_input(store, adapter)


def _refuse_a_change(store, adapter):
    changed = note_changed_input(store, adapter)
    if changed is not None:
        if words := changed_words(store.load()):
            raise UpdateError(words) from changed
        raise changed


def _settle(store, adapter):
    """What must hold before the first stop: no file changed since the update was prepared, and nobody is at work. The
    wait can take a while, so the files are looked at again after it: later, a change is found with every bot down."""
    _refuse_a_change(store, adapter)
    leaves = store.load().get("leaves") is not None
    if leaves:
        _refuse_a_team_that_runs(store, adapter)
    if _wait_for_all(store, adapter):
        _refuse_a_change(store, adapter)
    if (leaves or left_running(store.load())) and _wait_for_commands(store, adapter):
        _refuse_a_change(store, adapter)
    if leaves:  # a start that began before this change was on record has ended by now, and a later one is refused
        _refuse_a_team_that_runs(store, adapter)


def _refuse_a_team_that_runs(store, adapter):
    """End a change that takes a bot off its team where a bot of the team is up, or where its stop isn't through; and where
    what the bot leaves can't be moved as it is."""
    from .bot_left import refuse_unmovable
    from .bot_operations import BotLifecycleError, _confirm_stopped
    record = store.load()
    fleet, bot, left = record["mission_edit"]["fleet"], record["mission_edit"]["bot"], record["leaves"]
    team = {bot: (left["target"], left["unit"], left["bot_binding"]), **{
        row["declaration"]["bot"]: (row["target"], Path(row["declaration"]["source"]).name, row["bot_binding"])
        for row in (item["intent"] for item in record["consumers"].values())
        if row["bot_binding"] and row["declaration"]["fleet"] == fleet}}
    up = []
    for name, (target, unit, (_, label, tmpdir)) in sorted(team.items()):
        try:
            _confirm_stopped(adapter, Path(record["native_install_directory"]) / unit, target,
                             Path(tmpdir) / f"tmux-{os.getuid()}" / label)
        except BotLifecycleError:
            up.append(f"{fleet}/{name}")
    if up:
        _give_up(store, adapter, busy=up, up=True)
    try:
        refuse_unmovable(store.root, *_what_it_leaves(record))
    except (ValueError, OSError) as exc:
        _give_up(store, adapter, unread=f"{fleet}/{bot}", why=_said(exc))


def _what_it_leaves(record):
    """The folder of the bot that leaves, and that of its keys."""
    from .bot_left import keys_of
    edit = record["mission_edit"]
    return Path(record["leaves"]["bot_binding"][0]), keys_of(record["data_root"], edit["fleet"], edit["bot"])


def _set_aside(store, record):
    """Move what the bot leaves to its place, before any file of the team is written anew: until then the others have the
    rules about its folder, and those about the place they all have. Every bot that restarts is down."""
    import yaml
    from .bot_left import note_lead, set_aside
    edit = record["mission_edit"]
    home, keys = _what_it_leaves(record)
    before = yaml.safe_load(read_current_config(store.root, installation=store.installation)["fleets"][edit["fleet"]]["fleet"])
    record["leaves"]["folder"] = set_aside(store.root, record["request_id"], home, keys, {
        **{key: edit[key] for key in ("fleet", "bot", "bot_uid", "shown")}, "folder": str(home), "keys": str(keys),
        "at": _epoch(), "declared": before["fleet"]["bots"].get(edit["bot"])})
    note_lead(store.root, edit["fleet"], record["request_id"], before["fleet"].get("manager"))
    store.save(record)


def _end_with_the_bot(store, record, package):
    """The last of a change that takes a bot off its team: its stop is no longer asked for, and what the owner approved for it
    is taken back. The change isn't done before that is written, and each part can run again."""
    from .plane.team_off import take_back
    from .standalone.resources import get_resources
    from .stop_request import withdraw
    edit, left = record["mission_edit"], record["leaves"]
    if left.get("ended"):
        return
    package = package or get_resources(installation=store.installation, limit=None)
    withdraw(store.root, left["bot_binding"][1])
    if edit["taken_back"] is not None:
        take_back(store.root, package, edit["fleet"], edit["bot_uid"], edit["taken_back"], left.setdefault("asked", {}),
                  lambda: store.save(record))
    left["ended"] = True
    store.save(record)


#: Seconds that an update which leaves bots running looks for a moment without any claudlobby command. Most commands end
#: in an instant, but a bot also waits with one for an answer, up to a minute at a time.
_COMMANDS_S = 180


def _wait_for_commands(store, adapter):
    """To put its files in place, an update needs a moment in which no claudlobby command runs. Once every bot is down that
    comes by itself. A bot that keeps running can hold it back with a long command, and the others stay down meanwhile. So
    the moment is looked for once now, while nobody is down. For a command that begins later the update waits. True when
    there was one to wait for."""
    until, waited = time.monotonic() + _COMMANDS_S, False
    while True:
        try:
            os.close(_runtime_lock(store.installation, exclusive=True))
            return waited
        except RuntimeInUse:
            waited = True
            if time.monotonic() >= until:
                _give_up(store, adapter, command=True, limit_s=_COMMANDS_S)
            time.sleep(0.05)


#: Seconds an update waits for one look that finds every bot idle. All of them together take longer to end their turns
#: than the one bot that is waited for at its own stop (``_HANDOFF_CAPTURE_WAIT_S``).
_ALL_IDLE_WAIT_S = 1800


def _wait_for_all(store, adapter):
    """Wait until one look finds every bot idle that this update restarts. True when there was somebody to wait for.

    Nothing has been stopped by then, and no timer touched: a scheduled job turns away by itself while the update is at
    this phase. So a wait that runs out leaves nothing to put back, and neither does a bot that can't be looked at. The
    record keeps who it was, and the job closes the update for it, unless it adds something (``git_update.waited_words``).
    A bot that takes up work between the last look and its own stop is waited for there (``_checkpoint``)."""
    from .bot_operations import _HANDOFF_CAPTURE_POLL_S
    record, limit = store.load(), _ALL_IDLE_WAIT_S
    everybody = _restarting_units(record)
    busy = _at_work(store, record, everybody, adapter)
    if not busy:
        return False
    if not record.get("leads_told"):
        _tell_leads(store, adapter)
    waited, shown = dict.fromkeys(everybody, 0), None
    started_at, started = _epoch(), time.monotonic()
    looked = started
    while busy and looked - started < limit:
        if busy[0] != shown:
            shown, record = busy[0], store.load()
            record_progress_wait(record, "native_idle", unit=shown, limit=limit,
                                 started={"at": started_at, "monotonic": started})
            store.save(record)
        time.sleep(_HANDOFF_CAPTURE_POLL_S)
        now = time.monotonic()
        for key in busy:
            waited[key] += now - looked
        looked = now
        busy = (_at_work(store, record, busy, adapter, patient=True)
                or _at_work(store, record, everybody, adapter, patient=True))
    record = store.load()
    for key, seconds in waited.items():
        if seconds:
            times = record["consumers"][key].setdefault("times", {})
            times["waited_s"] = times.get("waited_s", 0) + round(seconds)
    record_progress_wait(record, settled=True)
    store.save(record)
    # The last look names everybody at work.
    if not busy or not (busy := _at_work(store, record, everybody, adapter)):
        return True
    _give_up(store, adapter, busy=[_name(record["consumers"][key]["intent"]) for key in busy], limit_s=limit)


def _give_up(store, adapter, **why):
    """End the update before its first stop. The record keeps why, and whether the update may close itself."""
    record = store.load()
    record["waited_out"] = {**why, **_may_close(store, record, adapter)}
    store.save(record)
    raise UpdateError(waited_words(record))


def _may_close(store, record, adapter):
    """Whether an update that gave up before its first stop may close itself, and the bots that went down since. While
    only their sessions are gone, this update can start them again, and a new one would take them as stopped, so it
    stays. Once their units are down too, closing it lets them start without a person (``past_finishing``). An addition
    never closes itself: its name and its files are reserved. A mission or project change does: the person who approved
    it is told that nothing was changed, and open it would hold back every approval, stop and other change. That
    nobody was stopped is asked of the service manager too, for every bot: where it can't tell, the change stays."""
    try:
        down = bots_that_went_down(record, adapter)
        asks = bool(down) or record.get("mission_edit") is not None
        finished = asks and past_finishing(record, adapter)
        stays = bool(down) and not finished
    except _UNREAD:
        down, stays = [], True
    return {"down": down, "can_close": (not stays and untouched_update(record) and record.get("addition_scope") is None
                                        and can_end(store, record))}


def _name(row):
    return f"{row['declaration']['fleet']}/{row['declaration']['bot']}"


#: What a look at a bot raises when the bot can't be looked at.
_UNREAD = (ValueError, OSError, subprocess.SubprocessError, RuntimeEvidenceError)


def _at_work(store, record, units, adapter, *, patient=False):
    """Those of these bots whose session is not idle now. One that can't be looked at ends the update. During a long
    wait (``patient``) it counts as at work instead: one look that fails must not end it, and the last look decides."""
    busy = []
    for key in units:
        row = record["consumers"][key]["intent"]
        try:
            idle = _idle(row, key, adapter)
        except _UNREAD as exc:
            if not patient:
                _give_up(store, adapter, unread=_name(row), why=_said(exc))
            idle = False
        if not idle:
            busy.append(key)
    return busy


def _idle(row, key, adapter):
    """Whether this bot's session is idle now. A bot whose session is gone has no turn to end."""
    from .native_session import NativeSessionError, observe
    directory, label, tmpdir = row["bot_binding"]
    try:
        return observe(adapter, Path(directory), label, tmpdir)["idle"]
    except NativeSessionError:
        if session_gone(row, key, adapter):
            return True
        raise


def _tell_leads(store, adapter, *, off=False):
    """Each team's lead hears once that the restart is near, and once more if it does not come after all."""
    from .planned_restart import lead_warning, restart_reason
    record, package = store.load(), getattr(adapter, "package", None)
    record["leads_told"] = not off
    store.save(record)
    # The same words to the same session are sent once in some hours. The event tells this run's from an earlier one's.
    event = "_".join(("restart", "off" if off else "near", record["request_id"].replace("-", "_"),
                      str(record["job_dispatch"]["attempt"])))
    for fleet, context in sorted(_fleets(store.root, record, package).items()):
        bots = _restarts_of(record, fleet)
        if bots == []:
            continue  # nothing of this team restarts
        try:
            _notify_lead(context, package, lead_warning(reason=restart_reason(record), off=off, bots=bots,
                                                        lead=context.fleet.manager),
                         record["request_id"], event)
        except Exception as exc:
            _say(f"claudlobby update: the lead of {fleet} was not told: {type(exc).__name__}")


def clear_restarting_marks(store):
    """Take this update's own planned-restart marks off bots it never stopped."""
    from .planned_restart import clear_marker, marker_path
    from .stop_record import read_line
    record = store.load()
    for bot_dir in _restarting(record):
        if (read_line(marker_path(bot_dir)) or {}).get("request_id") == record["request_id"]:
            clear_marker(bot_dir)


def _call_off(store, adapter):
    """The update ends before it stopped anything: a lead that heard of a restart hears that it does not come."""
    try:
        record = store.load() or {}
        if record.get("leads_told") and not stops_begun(record):
            _tell_leads(store, adapter, off=True)
    except Exception as exc:  # why the update stopped still stands
        _say(f"claudlobby update: the leads were not told that no restart comes: {type(exc).__name__}")


#: Bots that an update stops at the same time. Most of a stop is waiting until the session has ended.
_STOPS_AT_ONCE = 4
#: Seconds until the pass looks again whether the last bot's unit is masked.
_LOOK_AGAIN_S = 0.5


class _OneStop:
    """The update's record for one of several stops that run at the same time. Each works on a copy of its own, so a
    save takes over only what belongs to its own unit, into the newest record."""

    def __init__(self, store, key, lock, waits):
        self._store, self._key, self._lock, self._waits = store, key, lock, waits

    def __getattr__(self, name):
        return getattr(self._store, name)

    def load(self):
        with self._lock:
            return self._store.load()

    def save(self, record):
        key = self._key
        with self._lock:
            newest = self._store.load()
            newest["consumers"][key] = record["consumers"][key]
            if key in record.get("quiet", {}):
                newest["quiet"][key] = record["quiet"][key]
            units = (record.get("coverage") or {}).get("units", {})
            if key in units:
                newest["coverage"]["units"][key] = units[key]
            # The record holds one wait, the one a watch shows. With several, that is the first that still goes on.
            shown = (record.get("runner_progress") or {}).get("wait")
            if shown is not None and shown["unit"] == key:
                self._waits[key] = shown
            else:
                self._waits.pop(key, None)
            if self._waits:
                newest["runner_progress"]["wait"] = next(iter(self._waits.values()))
            else:
                record_progress_wait(newest)
            self._store.save(newest)


def _has_a_session(store, key, adapter):
    """Whether this is a running bot that was not asked to stop yet, with its session still there. One whose session is
    gone is marked."""
    progress = store.load()["consumers"][key]
    row = progress["intent"]
    return bool(row.get("kind") != "added" and row["bot_binding"] and row["disposition"] == "running"
                and progress.get("stop") is None and not mark_session_gone(store, key, adapter))


def _before_its_stop(store, key, adapter, give_way=None):
    """A running bot's conversation is saved before its stop."""
    if _has_a_session(store, key, adapter):
        _checkpoint(store, key, adapter, give_way)


def _stop_in_turn(store, key, adapter):
    """This bot's turn has come. One that took up work while it stood in line is not stopped, and has to go back to its
    wait. Whether it was stopped."""
    if _has_a_session(store, key, adapter):
        record = store.load()
        progress = record["consumers"][key]
        if not _idle(progress["intent"], key, adapter):
            return False
        progress.setdefault("times", {})["stopping"] = _epoch()
        store.save(record)
    _stop(store, key, adapter)
    return True


def _stop(store, key, adapter, *, bot=True):
    with undivided():
        quiesce_consumer(store, key, adapter)
        if bot:
            _note_stopped(store, key)


def _stop_together(store, keys, adapter):
    """Stop these bots, up to ``_STOPS_AT_ONCE`` at a time: as soon as one is down, the next one begins.

    The stops begin one after the other: the next one once the last one's unit is masked. systemd reads all units again
    whenever it masks one, and a bot whose file is parked but not masked yet would then read as not found. So a bot can
    stand in line after its look, and is looked at once more when its turn comes.

    When a stop fails, or the stage is ended, no other begins, and those under way go on to their end: one cut off
    halfway is never asked for again (``undivided``). Only a bot that is still at work is let go at once.
    """
    rows = store.load()["consumers"]
    lock, waits, failed = threading.Lock(), {}, []
    left, ready, saving, stopping, last = list(keys), [], {}, {}, None

    def over():
        return bool(ended or failed)

    def give_way():
        if over():
            raise UpdateError("the update stopped before this bot did")

    def last_is_masked():
        return last not in stopping or _is_masked(rows[stopping[last]]["intent"], stopping[last], adapter)

    def view(key):
        return _OneStop(store, key, lock, waits)

    with undivided() as ended, ThreadPoolExecutor(_STOPS_AT_ONCE) as pool:
        try:
            while saving or stopping or not over() and (left or ready):
                while left and not over() and len(saving) + len(ready) + len(stopping) < _STOPS_AT_ONCE:
                    key = left.pop(0)
                    saving[pool.submit(_before_its_stop, view(key), key, adapter, give_way)] = key
                if ready and not over() and last_is_masked():
                    key = ready.pop(0)
                    last = pool.submit(_stop_in_turn, view(key), key, adapter)
                    stopping[last] = key
                # It wakes by itself, because Python runs a signal's handler only in this thread.
                done, _ = wait([*saving, *stopping], _LOOK_AGAIN_S if ready else 1, FIRST_COMPLETED)
                for future in done:
                    at_stop = future in stopping
                    key = (stopping if at_stop else saving).pop(future)
                    if error := future.exception():
                        failed.append((key, error))
                    elif not at_stop:
                        ready.append(key)
                    elif not future.result():  # at work again
                        left.insert(0, key)
        except BaseException as error:  # the pool waits for all that is under way, so a bot at work has to be let go
            failed.append((None, error))
            raise

    def name(key):
        row = rows[key]["intent"]
        return _name(row) if (row.get("declaration") or {}).get("bot") else key

    def why(error):  # a native call's own words quote its whole command
        return _said(error) if isinstance(error, subprocess.SubprocessError) else error
    for key, error in failed[1:]:
        _say(f"claudlobby update: {name(key)} did not stop either: {why(error)}")
    if failed:
        key, error = failed[0]
        if not isinstance(error, (OSError, ValueError, RuntimeError, subprocess.SubprocessError)):
            raise error  # a fault in the program: its traceback is shown
        raise UpdateError(f"{name(key)} did not stop: {why(error)}") from error  # the alert quotes this line only


def _is_masked(row, key, adapter):
    """Whether systemd has this unit masked by now. launchd has no such step, and a unit without a file none to park."""
    if row["manager"] != "Linux" or not row.get("installed"):
        return True
    try:
        return adapter.unit_state(row["installed"][0]["path"], key).load == "masked"
    except (InventoryError, OSError, subprocess.SubprocessError):
        return False  # its stop ends in any case, and that counts too


def quiesce_operation(store, adapter):
    """Wait for every bot, then schedules first; keep the recorder available until all bots save/stop."""
    try:
        return _quiesce(store, adapter)
    except Exception:
        _call_off(store, adapter)
        raise


def _quiesce(store, adapter):
    record = _operation(store, "quiesce")
    store.verify_dependencies()
    if record.get("initialize", False):
        _fresh_root(store)
    elif record.get('conversion_scope') is not None:
        assert_conversion_retired(store)
        if not any(item.get('stop') or item.get('park') for item in record['consumers'].values()):
            conversion_baseline(store, adapter.package)
    elif read_current_config(store.root, installation=store.installation)["fingerprint"] != record["previous_config"]:
        raise UpdateError("effective configuration changed before quiescence")
    running = set(_restarting(record)) if not stops_begun(record) and record.get("candidate_render") else set()
    rendered = read_rendered(store.root, record["candidate_render"]) if running else None

    def check_startup():
        if rendered and (why := next(iter(_startup_problems(rendered, adapter, running).values()), None)):
            # The worker owns the alert and safe closure once scheduled work is fenced.
            _give_up(store, adapter, startup=why)

    check_startup()
    if "update_intent" in record:
        # An observed change permanently invalidates this approval, even if
        # the original bytes are put back before the next continuation.
        verify_prepared_update(store, adapter)
        if not stops_begun(record):
            _wait_for_all(store, adapter)
            # The first look probes every bot, even when none was busy.
            verify_prepared_update(store, adapter)
    elif not stops_begun(record):
        # A first install has no bot to wait for, and a conversion's bots still run the older version.
        if record.get("initialize", False) or record.get("conversion_scope") is not None:
            _refuse_a_change(store, adapter)
        else:
            _settle(store, adapter)
    check_startup()
    managers = {fleet: context.fleet.manager
                for fleet, context in _fleets(store.root, record, getattr(adapter, "package", None)).items()}
    # Every running bot is told before any stops: a send that finds a
    # teammate gone is then held for the restore, never failed, and status says the bot
    # is coming back. Each fleet's manager stops first among its bots, so the one bot
    # that dispatches and escalates never watches its teammates go one by one.
    _mark_restarting(record)
    def order(key):
        return _stop_order(key, record["consumers"][key]["intent"], managers)
    # What an earlier run stopped stays stopped, except on a Mac that has started again since.
    for key in sorted((key for key, item in store.load()["consumers"].items()
                       if item.get("stop") and item["intent"].get("manager") == "Darwin"), key=order):
        unload_again(store, key, adapter)
    left = sorted((key for key, item in store.load()["consumers"].items() if item.get("stop") != "done"), key=order)
    def group(key):
        turn, not_lead, _ = order(key)
        return turn, turn == 2 and not_lead
    for (turn, _not_lead), keys in groupby(left, key=group):
        if turn == 2:  # the bots: all leads are down before the first of the others stops
            _stop_together(store, list(keys), adapter)
            continue
        if turn in (0, 1):  # the timers, then what they start
            with undivided():
                keys = quiesce_together(store, list(keys), adapter)
        for key in keys:
            _before_its_stop(store, key, adapter)
            _stop(store, key, adapter, bot=bool(record["consumers"][key]["intent"]["bot_binding"]))
    return store.load()


def assert_operation_quiet(store, adapter):
    """Caller holds EX; capture proof and native quiet are freshly rechecked."""
    from .bot_operations import verify_checkpoint_after_stop
    record = _operation(store, "quiesce")
    if record.get('conversion_scope') is not None:
        assert_conversion_retired(store)
    for progress in record["consumers"].values():
        row = progress["intent"]
        if progress.get("stop") != "done":
            raise UpdateError("consumer stop has not completed")
        if row.get("kind") != "added" and row["bot_binding"] and row["disposition"] == "running":
            if progress.get("checkpoint") is not None:
                verify_checkpoint_after_stop(Path(row["bot_binding"][0]), progress["checkpoint"])
            elif not progress.get("session_gone"):
                raise UpdateError("running bot lacks its original checkpoint proof")
    look = quiet_look([item["intent"] for item in record["consumers"].values()], adapter)
    for key in record["consumers"]:
        observe_quiet(store, key, look)
    if record.get("initialize", False):
        _fresh_root(store)
        actual_schema = _schema(store, record["target"], initialize=True)
    else:
        actual_schema = _schema(store, record["target"])
    if actual_schema != record["sql_schema"]:
        raise UpdateError("Plane schema changed during quiescence")
    return store.load()


def _initialize_database(store):
    """Migrate only an owned staged DB, then atomically publish without overwrite."""
    from .plane.db import connect, db_path
    from .plane.migrations import migrate
    record = store.load()
    _fresh_root(store, record, committed=True)
    progress = record.setdefault("initialization", {}).get("database")
    if progress is None:
        store.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        if store.work.resolve() != store.work:
            raise UpdateError("initialization staging directory is redirected")
        fd, name = tempfile.mkstemp(prefix="initialize-plane-", suffix=".db", dir=store.work)
        try:
            info = os.fstat(fd)
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync(store.work)
        progress = {"path": name, "device": info.st_dev, "inode": info.st_ino, "state": "created"}
        record["initialization"]["database"] = progress
        store.save(record)  # Durable ownership precedes canonical schema writes.
    staged = Path(progress["path"])
    if staged.parent != store.work or not staged.name.startswith("initialize-plane-"):
        raise UpdateError("initialization staged database path changed")
    if progress["state"] != "published":
        info = staged.lstat()
        if (staged.resolve() != staged or not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid()
                or (info.st_dev, info.st_ino) != (progress["device"], progress["inode"])):
            raise UpdateError("initialization staged database changed")
        if progress["state"] == "created":
            conn = connect(staged)
            try:
                if migrate(conn) != record["sql_schema"] or conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise UpdateError("initialization schema did not complete")
            finally:
                conn.close()
            _sync(staged)
            progress.update(state="ready", sha256=hashlib.sha256(staged.read_bytes()).hexdigest())
            store.save(record)
        if hashlib.sha256(staged.read_bytes()).hexdigest() != progress["sha256"]:
            raise UpdateError("initialization staged schema bytes changed")
        final = db_path(store.root)
        try:
            os.link(staged, final)
        except FileExistsError:
            _initial_database(store, record)
        _sync(final.parent)
        progress["state"] = "published"
        store.save(record)
    _initial_database(store, record)
    if os.path.lexists(staged):
        if staged.is_symlink() or not os.path.samefile(staged, db_file(store.root)):
            raise UpdateError("initialization staged database identity changed")
        staged.unlink()
        _sync(store.work)
    if _schema(store, record["target"]) != record["sql_schema"]:
        raise UpdateError("initialized Plane schema changed")


def _initialize_identities(store, rendered, *, current=None):
    """Register the new teams' names; after an interruption, register them again.

    The only writer was this step, under the update lock with every recorder stopped, and it has
    ended. The names alone don't prove that its scan finished (the rest of the team's entries come
    after them), so it is sent whole again: the registry writes no second row for an unchanged entry.

    ``current`` is the committed configuration an addition builds on: only the new teams are
    registered, and every other team must keep exactly the identities it has."""
    from .standalone.resources import get_resources
    from .plane.registry_emit import RegistryScanError
    from .plane.ids import ensure_host_uid
    record = store.load()
    progress = record["initialization"].get("registry")
    if progress is not None and progress.get("state") == "complete":
        return
    package = get_resources(installation=store.installation, limit=None)
    # Existing owner preparation may already own the host UID. The canonical
    # minter validates/preserves it; this coordinator never creates IDs itself.
    ensure_host_uid(store.root / "state")
    record["initialization"]["registry"] = {"state": "pending"}
    try:
        with undivided():
            store.save(record)
            if current is None:
                rows = scan_registry(rendered, package=package)
            else:
                scan_registry(rendered, package=package, fleets=_added_fleets(record, rendered, current, package))
    except RegistryScanError as exc:
        record = store.load()
        record["initialization"]["registry"]["summary"] = exc.summary
        store.save(record)
        raise
    if current is None:
        identities = identity_bindings_from_registry(rendered, rows, package=package)
    else:
        identities = read_registry_identity_bindings(rendered, package=package)
    if current is not None and current["identities"] is not None:
        kept = {name: item for name, item in identities["fleets"].items() if name in current["fleets"]}
        if bot := added_bot(record):
            team = kept[bot["fleet"]]
            before = {name: uid for name, uid in team["bots"].items() if name != bot["name"]}
            if "was" in bot:
                # The approved new lead stands in the registry now, where the bot that worked alone stood.
                if (team["manager"], team["manager_uid"]) != (bot["name"], team["bots"][bot["name"]]):
                    raise UpdateError("the registered lead differs from the approved change")
                team = {**team, "manager": bot["was"], "manager_uid": before.get(bot["was"])}
            kept[bot["fleet"]] = {**team, "bots": before}
        if {**identities, "fleets": kept} != current["identities"]:
            raise UpdateError("registering the new names changed identities this computer already had")
    candidate = snapshot_from_plan(rendered, store.installation, record["target"], identities=identities,
                                   supervision=record["candidate_config"]["supervision"])
    # Identity capture alone may refine the prepared snapshot after schema creation.
    before = dict(candidate, identities=None)
    before["fingerprint"] = record["candidate_config"]["fingerprint"]
    if before != record["candidate_config"]:
        raise UpdateError("initial configuration changed while binding registry identities")
    record["candidate_config"] = candidate
    record["initialization"]["registry"]["state"] = "complete"
    store.save(record)


def restore_private_modes(installation):
    """Take back the group and other access an older updater's job gave the installed tree.

    That job wrote under its service manager's umask, 002 for an Ubuntu account in a
    group of its own. Its Git cutover left each changed source file 664 and each new
    directory 775, and an environment rebuild left ``env/bin`` 775. The owner guide
    refuses both. Publication is the first code of the target revision that an update
    runs after its cutover, and it runs before the update is done, so the update that
    brings this repair also repairs what its own older job wrote.

    The source loses write for group and other. The environment loses every group and
    other bit, and any setuid, setgid or sticky bit: the installer makes it wholly
    private, and the guide requires its directories exactly 0700. Only this account's
    directories and regular files change, a bit is never added, and no symbolic link is
    followed. A file its owner cannot read is left as it is: nothing reads it.
    """
    _drop_mode_bits(installation.source, 0o022)
    _drop_mode_bits(installation.environment, 0o7077)


def _drop_mode_bits(top, mask):
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            return
    except FileNotFoundError:
        return
    uid = os.getuid()

    def drop(fd):
        info = os.fstat(fd)
        if info.st_uid == uid and info.st_mode & mask:
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~mask)

    for _, _, names, directory in os.fwalk(top, follow_symlinks=False):
        drop(directory)
        for name in names:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or not info.st_mode & mask:
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
            except (FileNotFoundError, PermissionError):
                continue
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino):
                    drop(fd)
            finally:
                os.close(fd)


def _check_committed(store, record):
    current = read_current_config(store.root, installation=store.installation, revision=record["target"])
    if current != record["candidate_config"]:
        raise UpdateError("committed configuration differs from update")
    if "update_intent" in record:
        rendered = read_rendered(store.root, record["config_fingerprint"])
        verify_publication(rendered, store, applied=True)
    return current


def publish_operation(store):
    """Commit the effective snapshot before native restoration is admitted."""
    record = _operation(store, "environment", "publish", "commit", "restore")
    if record["phase"] == "restore":
        _check_committed(store, record)
        return record
    if (not record["maintenance"] or not record["git_complete"]
            or not record["dependencies"].get("environment_complete")
            or _head(store.installation) != record["target"]):
        raise UpdateError("publication requires verified target code/environment under maintenance")
    if record.get("initialize", False):
        _fresh_root(store, record, committed=True)
        actual_schema = _schema(store, record["target"], initialize=True)
    else:
        actual_schema = _schema(store, record["target"])
    if actual_schema != record["sql_schema"]:
        raise UpdateError("Plane schema changed before publication")
    if record.get('conversion_scope') is not None:
        assert_conversion_retired(store)
    rendered = read_rendered(store.root, record['config_fingerprint'])
    typed = "update_intent" in record
    if typed:
        store.verify_dependencies()
        _check_connectors(store, record, rendered)
        current = read_current_config(store.root, installation=store.installation)
        candidate = record["candidate_config"]
        if snapshot_from_plan(rendered, store.installation, record["target"], identities=current["identities"],
                              supervision=current["supervision"]) != candidate:
            raise UpdateError("the update no longer matches its approved configuration")
        if record["phase"] == "commit":
            verify_publication(rendered, store, applied=True)
        if current != candidate or record["phase"] != "commit":
            _check_selection(record, rendered, current, candidate)
    if record['phase'] in {'environment', 'publish'}:
        record["phase"] = "publish"
        store.save(record)
        if record.get("leaves") is not None:
            look_before_publication(rendered, store)  # a file that somebody saved since stops it before the folder moves
            _set_aside(store, record)
        apply_publication(rendered, store)
        record = store.load()
        record["phase"] = "commit"
        record_coverage(record, "committing")
        store.save(record)
    if record.get("initialize", False):
        _initialize_database(store)
        # The initializer has just proved this operation's published DB inode;
        # bind existing first-owner preparation before any registry/native writer.
        from .plane.owner_source import complete_first_fleet_source
        complete_first_fleet_source(store.root)
        _initialize_identities(store, rendered)
        record = store.load()
    elif record.get("addition_scope") is not None or added_bot(record) is not None:
        # This computer's database exists: only the new names are registered.
        record.setdefault("initialization", {})
        store.save(record)
        current = None
        if record["initialization"].get("registry", {}).get("state") != "complete":
            current = read_current_config(store.root, installation=store.installation)
            if current["fingerprint"] != record["previous_config"]:
                raise UpdateError("effective configuration changed before the new names were registered")
        _initialize_identities(store, rendered, current=current)
        record = store.load()
    interpreter = Path(record["host_interpreter"])
    restore_private_modes(store.installation)
    install_launcher(store.installation, interpreter=interpreter)
    install_updater(store.installation, interpreter=interpreter)

    def verify():
        if typed:
            verify_publication(rendered, store, applied=True)
        else:
            verify_authored_publication(rendered, store)

    edited = record.get("mission_edit") or added_bot(record)
    publish_current_config(record["candidate_config"], installation=store.installation,
                           expected_previous=record["previous_config"], before_replace=verify if typed or edited else None)
    if typed:
        # An interrupted replace may already have committed the snapshot. The idempotent
        # return skips before_replace, so prove the live generation before lifting the fence.
        _check_committed(store, record)
    record = store.load()
    record.update(phase="restore", maintenance=False, config_committed=True)
    record_coverage(record, "committed")
    store.save(record)
    return record


def _asked_to_stop(store, key, package):
    """Right before this update would start a bot again: a stop on record leaves it down. The
    stop has begun then, so the every-minute job finishes it once the update is done."""
    from . import stop_request
    from .bot_stop import team_goes
    if not stop_request.any_on_record(store.root):
        return
    record = store.load()
    progress = record["consumers"][key]
    row = progress["intent"]
    if (not row["bot_binding"] or row["disposition"] != "running" or row.get("kind") == "added"
            or progress.get("restore") not in (None, "files")):
        return
    label = row["bot_binding"][1]
    try:
        standing = stop_request.read_request(store.root, label)
        if standing is None:
            return
        if standing.team and not standing.begun:
            # A team that cannot be read cannot say that it runs on: its lead stays down, as asked.
            context = _fleets(store.root, record, package).get(row["declaration"]["fleet"])
            if (context is not None and team_goes(context) is None
                    and stop_request.leave_team_stop(store.root, label, by="operator", asked_ns=standing.asked_ns)):
                return
        if stop_request.begin(store.root, label, request_id=standing.request_id, mode=standing.mode) is None:
            return  # taken back meanwhile
    except Exception as exc:  # never holds an update up: a stop still on record is carried out after it
        print(f"stop-requests: a stop was not looked at ({type(exc).__name__})", file=sys.stderr, flush=True)
        return
    progress["stop_asked"] = True
    store.save(record)


def _restore_errors(record):
    return {key: item["restore_error"] for key, item in record["consumers"].items() if "restore_error" in item}


def _save_tried(store, record, key):
    """Save what became of one unit, and that this run has tried it, which the stage's watch and the schedules go by.

    In an update that is done, the list of what is down is saved with it. A `continue` that is cut off then leaves a
    list that is true, and one that is cut off after it brought the last unit back leaves a finished update (#2737).
    """
    record["consumers"][key]["tried"] = this_run(record)
    if record.get("phase") == "done":
        record["health_errors"] = _restore_errors(record)
    store.save(record)


def _restore_one(store, key, adapter, current, progress, *, ask=False, asked=None):
    """Put one unit back, and save what became of it.

    With `ask`, a bot is only asked to start, and what the watch of that start has to know is returned: hand it in as
    `asked` when the bot's turn comes. None is returned when it is settled already, because it failed or runs.
    """
    before, starting = asked or (progress, _epoch())
    ready = None
    try:
        # A bot this update left paused stays a health error until it runs
        # again or its stop is recorded, so every pass reads it again (#2699).
        if progress.get("restore") != "done" or progress["intent"].get("preserved_mask"):
            restore_consumer(store, key, adapter, current, **({"ask": True} if ask else {}))
        now, proof = store.load()["consumers"][key], progress.get("checkpoint")
        if ask and now.get("restore") != "done":
            return before, starting
        ready = _epoch()
        # Of a bot left down this update resumed no session; one started since may have a new one.
        resumed = now.get("outcome") != STARTED_SINCE and (not now.get("stop_asked") or (
            proof is not None and proof.get("kind") != "native-session-v1"))
        if proof is not None and resumed:
            from .bot_operations import retire_planned_checkpoint
            retire_planned_checkpoint(Path(progress["intent"]["bot_binding"][0]), proof)
    except (OSError, ValueError, RuntimeError) as exc:
        latest = store.load()
        # What a person is told is made from these three, and never from the error's text (git_update.failed_words).
        # The folder is left out: a path goes into no alert, so `own_account` only says that there is one.
        seen = exc.seen if isinstance(exc, WaitsAtFirstUse) else None
        latest["consumers"][key].update(restore_error=str(exc), no_token=isinstance(exc, NoTelegramToken),
                                        first_use=seen and {"screen": seen.screen, "own_account": bool(seen.folder)},
                                        service_back=service_is_back(adapter, latest["consumers"][key]))
        _note_start(latest["consumers"][key], before, starting, ready)
        _save_tried(store, latest, key)
    else:
        latest = store.load()
        for said in ("restore_error", "no_token", "first_use", "service_back"):
            latest["consumers"][key].pop(said, None)
        _note_start(latest["consumers"][key], before, starting, ready)
        if latest.get("phase") == "done" and _is_asked(latest, progress["intent"]):  # It has not answered yet.
            latest["consumers"][key]["restore_error"] = _SILENT
        _save_tried(store, latest, key)


#: How long a service gets to answer after a first start. One that keeps stopping is down for 5 seconds each time.
ANSWER_SECONDS = 15
_SILENT = "it was started, but it does not answer"


def _is_asked(record, row):
    """Whether `_ask_first_services` asks this unit: the recorder or the owner service, added by a computer's own first
    start on Linux. A start with a team and one on a Mac are left out: "Start again" doesn't remove those, and no update
    goes past a health error."""
    scope = record.get("initialization_scope")
    return (scope is not None and not scope["manifests"] and row["manager"] == "Linux"
            and row.get("kind") == "added" and row["enroll"] and row["enabled"] and (_recorder(row) or _owner(row)))


def _not_asked_yet(store):
    """Before a finished first start is tried again: what is asked counts as silent until all have answered, so that a
    try that is cut off never reads as finished."""
    record = store.load()
    for item in record["consumers"].values():
        if item.get("restore") == "done" and _is_asked(record, item["intent"]):
            item["restore_error"] = _SILENT
            item["tried"] = this_run(record)
    record["health_errors"] = _restore_errors(record)
    store.save(record)


def _owner_answers(service):
    from .commands.host_owner_setup import _ready
    settings, path = service
    if settings.get("origin"):
        return _ready(path, settings["origin"])
    try:  # It takes its address from Tailscale, and listens once it has one.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.2)
            connection.connect(str(path))
            return True
    except OSError:
        return False


def _ask_first_services(store, adapter, current):
    """The end of a computer's own first start: do the recorder and the owner service answer?

    The service manager calls a service started before it can answer, also one that ends right after and is started
    again and again. One without an answer is a health error, and only its answer takes that back. An owner service
    without an address in its settings waits for this computer's name on Tailscale before it listens. That is no
    error while it keeps running.
    """
    from .plane.daemon import probe_daemon, socket_path
    from .plane.owner_service import enrolled
    record = store.load()
    asked = {key: item["intent"] for key, item in record["consumers"].items()
             if item.get("restore") == "done" and _is_asked(record, item["intent"])}
    if not asked:
        return
    silent, wrong, service = set(asked), {}, None
    for key in filter(lambda key: _owner(asked[key]), asked):
        try:
            service = enrolled(current, "Linux")
            if service is None:
                raise UpdateError("the committed configuration has no owner service")
        except (OSError, ValueError, RuntimeError) as exc:
            silent.remove(key)
            wrong[key] = f"it was started, but its settings can't be read: {exc}"
    waits = service is not None and not service[0].get("origin")
    ran = stopped = down = False
    deadline = time.monotonic() + ANSWER_SECONDS
    while True:
        for key in sorted(silent):
            if _recorder(asked[key]):
                answers = probe_daemon(socket_path(store.root))
            else:
                answers = _owner_answers(service)
                if waits and not answers:
                    down = added_is_down(adapter, asked[key])
                    ran, stopped = ran or not down, stopped or ran and down
            if answers:
                silent.remove(key)
        if not silent or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    record = store.load()
    for key, row in asked.items():
        item = record["consumers"][key]
        item["tried"] = this_run(record)
        item.pop("restore_error", None)
        if key in silent and (_recorder(row) or not waits or stopped or down):
            item["restore_error"] = _SILENT
        elif key in wrong:
            item["restore_error"] = wrong[key]
    if record["phase"] == "done":
        record["health_errors"] = _restore_errors(record)
    store.save(record)


def _record_changed_teams(store, record, current):
    """The update's last step: registry scans for the rows that it left behind.

    A scan covers its team's own rows and those that other teams have too: the computer, the library, often a vault.
    So the team with the most rows behind goes first, and another follows only for a row that no finished scan has
    brought in.

    The registry itself says what is behind, so nothing is remembered between two runs: an update that was cut
    off and goes on finds a team it recorded up to date, and any other still behind. Nobody needs these rows to
    work. So every service was tried before this step, and a scan that fails doesn't fail the update: `registry_scans`
    on the record says why. (A new bot does need its row: `_initialize_identities` records it before it starts.)
    """
    from .standalone.resources import get_resources

    def note(fleet, said):
        record.setdefault("registry_scans", {})[fleet] = said
        store.save(record)

    @contextmanager
    def kept(fleet):
        try:
            yield
        except Exception as exc:
            note(fleet, _reason(record, exc))

    rendered = package = None
    behind = {}
    for fleet in sorted(current["fleets"]):
        with kept(fleet):
            rendered = rendered or read_rendered(store.root, record["config_fingerprint"])
            package = package or get_resources(installation=store.installation, limit=None)
            rows = registry_rows_behind(rendered, fleet, package=package)
            if rows:
                behind[fleet] = rows
            elif rows is None:
                note(fleet, "switched off")
    brought_in, scanned = set(), []
    for fleet in sorted(behind, key=lambda fleet: len(behind[fleet]), reverse=True):
        if behind[fleet] <= brought_in:
            continue
        scanned.append(fleet)
        with kept(fleet), undivided():  # cut in two, a scan can leave a removal that nothing confirms later
            scan_registry(rendered, package=package, fleets=[fleet])
            brought_in |= behind[fleet]
            for each in scanned:  # also one whose own scan failed, once others have brought all its rows in
                if behind[each] <= brought_in:
                    note(each, "recorded")


#: Turns in the order of a restore: the services, among them those that a timer starts, then the bots, then the timers.
_JOBS, _BOTS, _TIMERS = 2, 3, 4


def _finish(store, record, adapter):
    """Save that the update is done. Then put the notice of a restart in, or take it away, as this computer's settings
    said when the update was prepared.

    Only once everything is back: a first start that left something down can be started over, which refuses every
    unit that the start's record doesn't name. `host update continue` or the next update does it then. And only after
    "done" is saved, so that no cut leaves the job beside an unfinished start. A cut in between leaves a finished
    update without its change to the job, and the record says so.

    No bot needs this job. So a failure doesn't fail the update: the record says why, and the next update tries
    again."""
    record["phase"], wanted = "done", record.get("restart_notice")
    if wanted is None or record["health_errors"]:  # None: prepared by a version without it
        store.save(record)
        return
    record["restart_notice"] = {**wanted, "job": "failed: the update was cut off before that"}
    store.save(record)
    from .standalone.update_job import set_restart_notice
    try:
        said = set_restart_notice(store.installation, adapter, Path(record["native_install_directory"]),
                                  on=wanted["on"], preserve=record.get("update_intent") == "software")
    except Exception as exc:  # noqa: BLE001 - named in the record
        said = "failed: " + _reason(record, exc)
    record["restart_notice"] = {**wanted, "job": said}
    store.save(record)


def _place(key, row):
    """How long a bot's unit waits before it starts: a team's leads come first. The one that starts first is also the
    first to be watched, so the times on the record are close to those at which each was back, unless one before it
    doesn't come up."""
    unit = row.get("candidate") or row.get("generated")
    if not row["bot_binding"] or not unit:
        return 0
    try:
        return boot_delay(key, base64.b64decode(unit["content"]["base64"]))
    except (KeyError, ValueError, RuntimeError):
        return 0  # its own turn says what is wrong with it


def _ask_bots(store, adapter, current, keys):
    """On Linux, ask for the start of every bot that is to run before the first one is waited for (`asks_first`).

    Each unit waits its own few seconds before it starts, so they come up one shortly after the other, as after a
    restart of the computer. One start after the other would add up all of these waits, and each bot's own time.

    What an update that is cut off here has asked for stays "pending", so `continue` watches it and asks for the rest,
    and for one that is neither up nor on its way by then (`ask_again`).
    """
    asked = {}
    for key in keys:
        ask_again(store, key, adapter)
        if not asks_first(store.load()["consumers"][key]):
            continue
        with undivided():
            _asked_to_stop(store, key, getattr(adapter, "package", None))
            progress = store.load()["consumers"][key]
            if asks_first(progress):
                asked[key] = _restore_one(store, key, adapter, current, progress, ask=True)
    return asked


def _new_leads(record, current):
    """Each team that this update adds, with the bot that leads it, while the record has no `lead_ready` for it. No team
    for any other update, and none when the committed teams can't be read that way: no cue is written then, and
    nothing waits for one."""
    try:
        manifests = (record.get("addition_scope") or {}).get("manifests")
        if not manifests:
            return {}
        noted, leads = record.get("lead_ready") or {}, current["identities"]["fleets"]
        return {team: leads[team]["manager"] for team, item in current["fleets"].items()
                if item["manifest"] in manifests and team not in noted}
    except (KeyError, TypeError, AttributeError):
        return {}


def _note_lead_ready(store, leads):
    """Write the cue that a new team's lead can be written to, `lead_ready` on the record, once for each team: the lead's
    unit, and when this run saw it. Returns the teams that still have none.

    It is a cue for whoever waits to let a person write to the team (`installation._setup_wait`). What allows that
    reads the lead's row itself (`git_update.lead_proven`), as this does, so the cue only comes when that would hold.
    It also waits for the lead's own first prompt to be in (`turn_marks.still_starting`): before that a message would
    wait behind the start, and fail when the start takes too long. Nothing waits for the prompt here: the turn of
    each later bot looks again, and so does a run that goes on later, for a lead that an earlier run brought up. A
    team that has its cue keeps it, with its time.

    Nothing of the update depends on the cue, so nothing that goes wrong here ends the restore."""
    try:
        record = store.load()
        noted = dict(record.get("lead_ready") or {})
        for team, manager in sorted(leads.items()):
            if team in noted or not lead_proven(record, team, manager):
                continue
            key = lead_unit(record, team, manager)
            directory, label, _tmpdir = record["consumers"][key]["intent"]["bot_binding"]
            if still_starting(Path(store.root), label, Path(directory).name):
                continue  # its own first prompt is not in yet
            noted[team] = {"unit": key, "at": _epoch()}
        if noted != (record.get("lead_ready") or {}):
            record["lead_ready"] = noted
            store.save(record)
        return {team: manager for team, manager in leads.items() if team not in noted}
    except Exception as exc:  # noqa: BLE001 - a cue only: the update goes on without it
        _say(f"claudlobby update: the cue that a new team's lead is ready was not written ({type(exc).__name__})")
        return leads


def _check_delivery_group(record, adapter):
    """A session can disappear while another member of the team starts."""
    for key in _restarting_units(record):
        item = record["consumers"][key]
        if "restore_error" not in item and not item.get("stop_asked"):
            try:
                check_delivery_recipient(item, adapter)
            except (OSError, ValueError, RuntimeError) as exc:
                item["restore_error"] = str(exc)


def restore_operation(store, adapter):
    """Record per-consumer health without revoking the committed cutover."""
    record = _operation(store, "restore", "done")
    if not record.get("config_committed"):
        raise UpdateError("restore requires the exact committed configuration")
    current = _check_committed(store, record)
    if record["phase"] == "done" and not record.get("health_errors"):
        return record
    if record["phase"] == "done":
        if record.get("update_intent") or _delivery_pending(store, record):
            # A cut after the last successful restore must still allow the held drain to continue.
            record["phase"] = "restore"
            store.save(record)
        _not_asked_yet(store)
    def turn(key):
        return _restore_turn(record["consumers"][key]["intent"])
    keys = sorted(record["consumers"], key=lambda key: (turn(key), _place(key, record["consumers"][key]["intent"]), key))
    leads = _new_leads(record, current)  # of the teams this update adds, until each has its cue
    for which, keys in groupby(keys, key=turn):
        keys = list(keys)
        asked = _ask_bots(store, adapter, current, keys) if which == _BOTS else {}
        if which in (_JOBS, _TIMERS):
            with undivided():
                restore_together(store, keys, adapter, current)
        for key in keys:
            if leads and which == _BOTS:
                leads = _note_lead_ready(store, leads)  # after the turn of the bot before this one
            progress = store.load()["consumers"][key]
            if progress.get("restore") == "done" and not progress.get("restore_error"):
                continue
            if progress.get("restore") == "done" and _is_asked(record, progress["intent"]):
                continue  # below
            if key in asked and asked[key] is None:
                continue  # settled when it was asked for
            with undivided():
                _asked_to_stop(store, key, getattr(adapter, "package", None))
                _restore_one(store, key, adapter, current, progress, asked=asked.get(key))
        if leads and which == _BOTS:
            leads = _note_lead_ready(store, leads)  # after the last bot's turn
    _ask_first_services(store, adapter, current)
    record = store.load()
    if not record.get("restarted_notified"):
        # Close admission before concluding the queue is empty. A racing send
        # checks its marker again after writing its copy.
        pending = _delivery_pending(store, record)
        if not pending:
            _clear_restart_markers(store.root, record)
            pending = _delivery_pending(store, record)
        if pending:
            _check_delivery_group(record, adapter)
        record["health_errors"] = _restore_errors(record)
        if not pending or not record["health_errors"].keys() & set(_restarting_units(record)):
            if pending:
                _clear_restart_markers(store.root, record)
                if "restart_notices" not in record:
                    record.setdefault("restart_drain", {})
            _resume_restarted(store, record, getattr(adapter, "package", None))
            record["restarted_notified"] = True
            store.save(record)
    else:
        record["health_errors"] = _restore_errors(record)
    if record.get("leaves") is not None:
        _end_with_the_bot(store, record, getattr(adapter, "package", None))
    _record_changed_teams(store, record, current)
    if record.get("update_intent"):
        _check_committed(store, record)
    _finish(store, record, adapter)
    return record
