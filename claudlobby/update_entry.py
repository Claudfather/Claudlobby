"""Private short-lived application stages of the independent Git updater.

No ordinary CLI dispatch or environment flag grants this route. The calling
coordinator supplies its inherited locked descriptors and original request.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .git_update import (MissionConflict, UpdateError, UpdateStore, _head, _verify_inherited_lock, _candidate_revision,
                         _legacy_notice_failed, _notice_incomplete, _pending_files, healthy_done, settled_update,
                         _first_upgrade_candidate_stage, _initialization_scope, _check_initialization_intent, _pending, _plain,
                         _STAGE_TIMEOUT, added_bot, closing_update, protect_declaration_links, unconsented_candidate,
                         unfinalized_addition, unfinalized_update)
from .standalone.installation import read_installation


def _retire_completed_render(store, adapter=None, *, require_basis=None):
    """Persist exact cleanup intent before removing completed owned render files. ``require_basis`` is the kind of
    update that needs the published settings: a software update cannot keep one that nothing here can compare."""
    store._assert_locked()
    record = store.load()
    if record is None or _pending(record):
        raise UpdateError("pending update render must be retained")
    # Save this generation's evidence in the same write as the retirement
    # intent. An interrupted retirement must never depend on a deleted blob.
    # An earlier stage error cannot confer proof, even when retirement clears it.
    if (healthy_done(record) and not record.get("render_retirement")
            and (store.work / "render").exists() and adapter is not None):
        from .active_config import read_current_config
        from .config_evidence import named_proof
        from .config_plan import PlanError, read_rendered
        from .config_staging import _publication_basis
        from .standalone.update_job import observe_restart_notice

        try:
            rendered = read_rendered(store.root, record["config_fingerprint"])
            proof = named_proof(rendered.effects.get("settings_proof"), rendered.effects.get("settings_gaps", {}))
            previous_notice = record.get("restart_notice") or {}
            if proof and all(proof.values()) and (require_basis or previous_notice.get("job") in {"off", "in place"}):
                current = read_current_config(store.root, installation=store.installation)
                enrolled = observe_restart_notice(store.installation, adapter, Path(record["native_install_directory"]))
                record["retired_basis"] = _publication_basis(
                    store.installation, current, record, restart_notice_enrolled=enrolled, package=adapter.package)
        except (PlanError, UpdateError):
            # Only a request that needs the proof stops for it. Any other update goes on without it.
            if require_basis:
                raise
    if require_basis:
        basis = record.get("retired_basis" if record.get("config_committed") else "publication_basis")
        if not basis or require_basis == "software" and basis.get("gaps"):
            raise UpdateError("published settings unknown: no verified previous render")
    _retire_render(store, record, record["config_fingerprint"], "completed")


def _retire_unconsented_render(store):
    """Retire a candidate render nothing consented to, so continuing renders it afresh.

    Only for `unconsented_candidate`, never once finalized, bound or dispatched, and for a
    preparation that did not finish and is taken away whole: an addition (`unfinalized_addition`),
    or an ordinary update that is being closed (`unfinalized_update`).
    The frozen intent stays; only `candidate_render` and its owned files go, with
    the same recorded cleanup intent a completed render's retirement keeps, so an
    interruption resumes it. A render the record never named (the render stage
    stopped after writing it) is read by its own manifest's digest and must
    still be this operation's target.
    """
    from .config_plan import _digest, _json
    store._assert_locked()
    record = store.load()
    closed = unfinalized_update(record) and closing_update(store, record) is not None
    if not unconsented_candidate(record) and not unfinalized_addition(record) and not closed:
        raise UpdateError("candidate render has consent or effects; retained")
    intent = record.get("render_retirement")
    fingerprint = intent.get("fingerprint") if isinstance(intent, dict) else record.get("candidate_render")
    if fingerprint is None:
        directory = store.work / "render"
        if not os.path.lexists(directory):
            return
        manifest = directory / "render.json"
        if directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            raise UpdateError("candidate render is redirected or incomplete; retained")
        fingerprint = _digest(_json(json.loads(manifest.read_bytes())))
    if record.get("candidate_render") not in (None, fingerprint):
        raise UpdateError("candidate render cleanup intent changed")
    _retire_render(store, record, fingerprint, "candidate")
    if closed and record.get("promotion") is not None:
        return  # Keep the frozen fingerprint and cleanup intent until the refusal receipt replaces them.
    record = store.load()
    record.pop("candidate_render", None)
    record.pop("awaiting_review", None)
    record.pop("render_retirement", None)
    store.save(record)


def _retire_closed_update(store):
    """An update that was closed before it touched anything: its marks on the bots, then its render."""
    from .update_operation import clear_restarting_marks
    store._assert_locked()
    if closing_update(store, store.load()) is None:
        raise UpdateError("update was not closed; retained")
    clear_restarting_marks(store)
    record = store.load()
    _retire_render(store, record, record["config_fingerprint"], "closed")


def _retire_render(store, record, fingerprint, kind):
    """Remove the owned render `fingerprint` names, recording the exact files first."""
    from .config_plan import read_rendered
    import hashlib
    import re
    import stat

    directory = store.work / "render"
    if directory.is_symlink() or directory.resolve() != directory:
        raise UpdateError(f"{kind} render directory is redirected")
    intent = record.get("render_retirement")
    if intent is None:
        if not directory.exists():
            return
        rendered = read_rendered(store.root, fingerprint)
        if rendered.revision != record["target"]:
            raise UpdateError(f"{kind} render belongs to another target")
        if {path.name for path in directory.iterdir()} != {"render.json", "files"}:
            raise UpdateError(f"{kind} render includes unknown scratch; retained")
        files = directory / "files"
        if files.is_symlink() or not files.is_dir() or files.resolve() != files:
            raise UpdateError(f"{kind} render content directory is redirected")
        referenced = set()
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "sha256" and isinstance(item, str):
                        referenced.add(item)
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(rendered.payload())
        paths = [directory / "render.json"]
        for path in files.iterdir():
            if path.name not in referenced or path.is_symlink() or not path.is_file():
                raise UpdateError(f"{kind} render includes unknown content; retained")
            rendered.blob(path.name)
            paths.append(path)
        intent = {"fingerprint": fingerprint,
                  "directories": {"": stat.S_IMODE(directory.stat().st_mode),
                                  "files": stat.S_IMODE(files.stat().st_mode)},
                  "files": {str(path.relative_to(directory)): {
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                      "mode": stat.S_IMODE(path.stat().st_mode)} for path in paths}}
        record["render_retirement"] = intent
        store.save(record)
    # This narrowly recorded set survives deletion of the original manifest or
    # any blob. Missing owned paths are complete; changed or foreign paths refuse.
    if (not isinstance(intent, dict) or set(intent) != {"fingerprint", "directories", "files"}
            or intent["fingerprint"] != fingerprint
            or not isinstance(intent["directories"], dict) or set(intent["directories"]) != {"", "files"}
            or not isinstance(intent["files"], dict) or "render.json" not in intent["files"]):
        raise UpdateError(f"{kind} render cleanup intent changed")
    for name, mode in intent["directories"].items():
        if type(mode) is not int or mode < 0 or mode > 0o777:
            raise UpdateError(f"{kind} render cleanup directory mode is invalid")
        path = directory / name
        if os.path.lexists(path) and (path.is_symlink() or not path.is_dir()
                or path.resolve() != path or stat.S_IMODE(path.stat().st_mode) != mode):
            raise UpdateError(f"{kind} render cleanup directory changed")
    for name, saved in intent["files"].items():
        if (name != "render.json" and re.fullmatch(r"files/[0-9a-f]{64}", name) is None
                or not isinstance(saved, dict) or set(saved) != {"sha256", "mode"}
                or not isinstance(saved["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", saved["sha256"]) is None
                or type(saved["mode"]) is not int or not 0 <= saved["mode"] <= 0o777):
            raise UpdateError(f"{kind} render cleanup file intent changed")
        path = directory / name
        if os.path.lexists(path) and (path.is_symlink() or not path.is_file()
                or stat.S_IMODE(path.stat().st_mode) != saved["mode"]
                or hashlib.sha256(path.read_bytes()).hexdigest() != saved["sha256"]):
            raise UpdateError(f"{kind} render cleanup file changed")
    if not directory.exists():
        return
    # A declaration can be relinked during review or interrupted cleanup. Even
    # a decline or an apply without a settings proof must preserve its target.
    from .active_config import config_absent, read_current_config
    if not config_absent(store.root):
        current = read_current_config(store.root, installation=store.installation)
        protect_declaration_links(current, directory)
    if any(path.name not in {"render.json", "files"} for path in directory.iterdir()):
        raise UpdateError(f"{kind} render includes unknown scratch; retained")
    files = directory / "files"
    if files.exists() and any("files/" + path.name not in intent["files"] for path in files.iterdir()):
        raise UpdateError(f"{kind} render includes unknown content; retained")
    for name in sorted(intent["files"]):
        (directory / name).unlink(missing_ok=True)
    if files.exists():
        files.rmdir()
    directory.rmdir()


def _authorize_initialization(store, scope, package):
    """The canonical cold operator gate and observed native placement, before effects."""
    import platform
    from .commands.operator_context import require_operator_context
    from .supervision_inventory import Adapter, _catalog
    from .update_operation import _fresh_root

    require_operator_context()  # Existing cold-setup gate; no committed runtime exists yet.
    _fresh_root(store)
    scope = _initialization_scope(scope)
    for manifest in scope["manifests"]:
        path = _plain(Path(manifest))
        if not path.is_file():
            raise UpdateError("initialization manifest is not an existing authored file")
    directory = _plain(Path(scope["directory"]))
    manager, _, directories, _, _ = _catalog(Adapter(package).catalog())
    if manager != platform.system() or directory not in directories:
        raise UpdateError("initial native directory is not observed in this host manager catalog")
    return {"directory": str(directory), "revision": package.source_revision}


def _authorize_conversion(store, package):
    """Explicit local operator ancestry over verified original native evidence."""
    from .commands.operator_context import require_operator_context
    from .update_conversion import read_sealed_baseline
    from .update_operation import conversion_baseline
    from .supervision_inventory import Adapter, collect_enrollment, is_unit_template, _catalog
    from .update_services import read_whole_inventory
    require_operator_context()
    record = store.load()
    baseline = (conversion_baseline(store, package) if record is not None and record.get('conversion_scope')
                else read_sealed_baseline(store.root, package=package))
    adapter = Adapter(package)
    manager, domain, _, _, _ = _catalog(adapter.catalog())
    if (manager, domain) != (baseline.manager, baseline.domain):
        raise UpdateError("sealed conversion requires its original native manager domain")
    inventory = read_whole_inventory(lambda: collect_enrollment(
        store.root, baseline.declarations, adapter=adapter, historical_release=baseline.release,
        **({"historical_parked": baseline.parked} if getattr(baseline, "parked", None) else {})).require_complete())
    checked = 0
    for unit in inventory.units:
        parked = next((row for row in getattr(baseline, "parked", {}).values() if row["target"] == unit.target), None)
        if is_unit_template(unit.target) or not unit.installed and parked is None:
            continue
        installed = unit.installed[0].path if unit.installed else Path(parked["snapshot"]["path"])
        checked += 1
        if adapter.caller_status(installed, unit.target, str(os.getpid())) != 0:
            raise UpdateError('sealed conversion requires a proven external local operator')
    if not checked:
        raise UpdateError('sealed conversion has no native ancestry evidence')
    return {'directory': str(baseline.install_directory), 'revision': package.source_revision,
            'conversion_scope': {'selection': baseline.selection, 'selector_sha256': baseline.selector_sha256,
                                 'evidence': baseline.evidence}}


def _verify_notice(store, record, current):
    """An interrupted last effect belongs to the exact committed generation."""
    from .config_plan import read_rendered

    rendered = read_rendered(store.root, record["config_fingerprint"])
    if (not record.get("finalized") or not record.get("git_complete") or record["maintenance"]
            or record.get("candidate_config") != current or rendered.revision != current["revision"]
            or record["target"] != current["revision"] or not record.get("job_dispatch")
            or record["native_install_directory"] != current["supervision"]["directory"]
            or rendered.effects["restart_notice"] is not record["restart_notice"].get("on")
            or any(row.get("restore_error") for row in record["consumers"].values())):
        raise UpdateError("cannot verify the original restart notice choice and committed generation")


def _authorize_current(store, installation, package, *, mission_owner=False, puts_back=False):
    """The current application's operator gate, then its committed native placement. ``puts_back``: the request
    is a review of settings, which writes a missing published service file again.

    The gate reads itself again while its only refusal is the unit catalog changing
    during its inventory, and at most 3 times within 5 s while it finds only loaded
    jobs it could not observe; no re-read starts after
    ``supervision_inventory.SETTLE_S`` (120 s), so it answers within that plus one
    read, well within the 1,200 s the updater gives this stage
    (``git_update._STAGE_TIMEOUT``).
    """
    from .active_config import read_current_config
    if mission_owner:
        # The same verified foreground caller or enrolled owner process as the other
        # owner actions. The parent separately binds the exact grant before reservation.
        from types import SimpleNamespace
        from .plane.owner_service import admitted_action, check_action_process
        def check(caller):
            check_action_process(caller.root, caller.package)
        admitted_action(check)(SimpleNamespace(root=store.root, package=package))
    else:
        from .commands.operator_context import require_operator_context
        require_operator_context(store.root, puts_back=puts_back)
    from .supervision_inventory import Adapter
    snapshot = read_current_config(store.root, installation=installation, revision=package.source_revision)
    return _publication_facts(store, snapshot, Adapter(package))


def _publication_facts(store, snapshot, adapter):
    """Read the committed settings and enrollment after the caller is authorized."""
    record = store.load()
    if _notice_incomplete(record) or _legacy_notice_failed(record):
        _verify_notice(store, record, snapshot)
    placement = snapshot.get("supervision")
    if placement is None:
        raise UpdateError("current configuration has no committed native placement")
    result = {"directory": placement["directory"], "revision": snapshot["revision"],
              "publication": snapshot["fingerprint"], "has_fleets": bool(snapshot["fleets"])}
    if snapshot["fleets"]:
        # A declined proposal may have no candidate. The committed publication is authoritative.
        result["pending_files"] = _pending_files(snapshot)
        from .update_notes import notes_it_ends
        if (line := notes_it_ends(store.root)) is not None:
            result["notes_it_ends"] = line
    if record and not record.get("config_committed") and record.get("publication_basis") and (
            record.get("declined_render") or settled_update(record)):
        from .standalone.update_job import observe_restart_notice
        result["restart_notice"] = observe_restart_notice(store.installation, adapter, Path(placement["directory"]))
    return result


def _observe_notice(store, record, adapter):
    """Read the notice at the exact published placement for an older retained worker."""
    from .active_config import read_current_config
    from .supervision_inventory import _catalog
    from .standalone.update_job import observe_restart_notice

    current = read_current_config(store.root, installation=store.installation, revision=record["target"])
    placement = current.get("supervision")
    if (not (healthy_done(record) or _notice_incomplete(record)) or record.get("candidate_config") != current
            or not placement or record["native_install_directory"] != placement["directory"]):
        raise UpdateError("restart notice differs from the committed generation")
    manager, domain, *_ = _catalog(adapter.catalog())
    if (manager, domain) != (placement["manager"], placement["domain"]):
        raise UpdateError("restart notice manager differs from the committed placement")
    return observe_restart_notice(store.installation, adapter, Path(placement["directory"]))


def _authorize(store, installation, package, record, proposed, args):
    """The authorization this request needs. The updater shows one line of a refusal, cut to a length,
    so what to do next comes first in it and the reason after."""
    from .command_result import CommandFailure
    if record is not None:
        _check_initialization_intent(record, proposed)
    pending = _pending(record) and not _notice_incomplete(record)
    scope = proposed if proposed is not None else (record.get('initialization_scope') if pending else None)
    try:
        if args.convert_sealed or pending and record.get('conversion_scope') is not None:
            return _authorize_conversion(store, package)
        if scope is not None:
            return _authorize_initialization(store, scope, package)
        return _authorize_current(store, installation, package, mission_owner=args.mission_owner,
                                  puts_back=args.settings or pending and record.get("update_intent") == "settings")
    except CommandFailure as refused:
        hint = refused.error.hint
        raise UpdateError(f"{hint}; {refused.error.message}" if isinstance(hint, str)
                          else refused.error.message) from refused


def _render_paths(store, record, package):
    """Select original manifest paths with candidate resources, without a second composer."""
    from .active_config import read_current_config
    from .paths import Paths
    scope = record.get("initialization_scope")
    if scope is not None:
        manifests = _initialization_scope(scope)["manifests"]
    elif record.get('conversion_scope') is not None:
        from .update_operation import conversion_baseline
        baseline = conversion_baseline(store, package)
        manifests = [str(baseline.contexts[name].paths.fleet_yaml) for name in sorted(baseline.contexts)]
    else:
        current = read_current_config(store.root, installation=store.installation)
        manifests = [item['manifest'] for item in current['fleets'].values()]
        # An addition renders the committed teams and its own new team files, and nothing else:
        # any other team file under local/ is still refused by the render.
        manifests += list((record.get("addition_scope") or {}).get("manifests", {}))
    paths = [Paths(store.root, package=package, fleet_dir=(None if Path(manifest).parent == store.root
              else Path(manifest).parent)) for manifest in manifests]
    if any(str(paths_item.fleet_yaml) != manifest for paths_item, manifest in zip(paths, manifests)):
        raise UpdateError("rendered manifest differs from its original authored scope")
    return paths


def _untyped_upgrade(store, record):
    """This coordinator marks every public version selection. An older one may
    omit the marker. Only identical coordinator code establishes the same
    private operation contract for an unmarked request."""
    from .git_update import _git

    if record.get("update_intent") or record.get("mission_edit") or not unfinalized_update(record):
        return False
    before, target = record["before"], record["target"]
    return before != target and _git(
        store.installation, "diff", "--quiet", "--no-ext-diff", "--no-textconv",
        before, target, "--", "claudlobby/git_update.py", check=False).returncode != 0


_CANNOT_VERIFY = "cannot verify local inputs for the current publication. Check claudlobby host update status --full"


def _taken_as_they_are(rendered) -> bool | None:
    """Whether the person takes the computer's own files as they are now, where nobody can say what changed in them. None
    without a terminal."""
    from .commands.connector_keys import NoTerminal, open_terminal
    from .local_files import as_they_are

    accounts = as_they_are(rendered.effects["local_files"])
    try:
        with open_terminal() as terminal:
            terminal.say("", "The last update kept no list of this computer's own files that this version can compare, so "
                         "nobody can say whether one of them changed since. They say how your bots behave, and what may run "
                         "without asking:",
                         "  the files that you wrote for a team, the host settings, ~/.gitconfig and who may write to a bot on "
                         "Telegram,",
                         "  and the settings of each Claude account that a bot uses. In them now:",
                         *("    " + line for line in accounts),
                         "Check that these are the accounts that your bots have used so far.", "",
                         "With yes, the update takes these files as they are, and from now on it keeps a list that names what "
                         "changes. Without it, nothing changes here.", "")
            # It ends by itself before the updater would stop this stage, also when the lists bring a second question, and
            # then says how to see it again.
            return terminal.ask("Type yes to go on: ", within=_STAGE_TIMEOUT / 3).lower() in ("y", "yes")
    except NoTerminal:
        return None


def _require_the_same_files(was, rendered, root):
    """``was``: the teams with their two lists, whose files were found as published, or were taken as they are. The one list
    can bring a file that no bot had, so ``rendered`` only has to have read the same ones."""
    from .local_files import begins, changes, named

    found = changes(was.effects.get("local_files"), rendered.effects.get("local_files"))
    if found is None:
        raise UpdateError(_CANNOT_VERIFY)
    if found:
        raise UpdateError(begins(account=found.accounts or found.moved) + " That was while this update was being prepared. "
                          f"To see it, run claudlobby host update apply again. Changed: {named(found, root)}.")


def _require_published_inputs(store, record, rendered, account):
    """An explicit apply accepts the version's own changes. Local inputs such as a team's
    library and templates need settings review even when its declarations are unchanged.
    ``account`` is the `account_settings_digest` of this render."""
    from .active_config import read_current_config
    from .config_evidence import compare_settings, refused_inputs
    from .config_plan import _digest, _json
    from .local_files import NOT_TAKEN, why_unproven
    from .update_operation import _require_published_declarations

    current = read_current_config(store.root, installation=store.installation, revision=record["before"])
    # Asked here too, and not only at prepare: before anybody is asked anything, and older coordinators never did.
    _require_published_declarations(rendered, current)
    basis, why, untold = record.get("publication_basis"), None, False
    if basis is None:
        why, untold = why_unproven(rendered.effects.get("local_files"), store.root), True
    elif (isinstance(basis, dict) and basis.get("publication") == current["fingerprint"]
            and basis.get("revision") == current["revision"]
            and compare_settings(basis.get("settings"), rendered.effects.get("settings_proof"))["inputs"] != "unknown"):
        why, untold = refused_inputs(basis, rendered.effects, store.root, account)
        if why is None:
            return
    if why and record.get("require_clean"):
        # Rendered again, for a download or after an interruption: the same files need no second yes.
        shown = _digest(_json(rendered.effects.get("local_files")))
        if untold and record.get("files_taken") == shown:
            return
        if untold and (taken := _taken_as_they_are(rendered)) is not None:
            if taken:
                record["files_taken"] = shown
                store.save(record)  # The lists can bring a second question, and a run can be cut off there.
                return
            why = NOT_TAKEN
        if untold:
            record["needs_yes"] = True
            store.save(record)
        raise UpdateError(why)
    raise UpdateError(_CANNOT_VERIFY)


def _render_candidate(store, record, package):
    """Render the candidate for this record with the computer's own root and package.

    The list of teams may be empty: a start record, and any later update of a
    computer whose committed configuration lists no team.
    """
    from .config_evidence import account_settings_digest
    from .config_plan import AccountOverride, ConfigInputChanged
    from .config_staging import render_git_configuration
    from .connector_conversion import rewritten_files
    from .git_update import _FIRST_UPGRADE_PREDECESSOR, _WEBSITE_PREDECESSOR, _WEBSITE_RECOVERY, _website_translation

    # Both old coordinators retire the published render before this stage gets control.
    if record.get("before") == _WEBSITE_PREDECESSOR and (
            _untyped_upgrade(store, record) or record.get("update_intent") == "software"
            and not _website_translation(record.get("publication_basis"))):
        raise UpdateError(_WEBSITE_RECOVERY)
    if record.get("before") == _FIRST_UPGRADE_PREDECESSOR and _untyped_upgrade(store, record):
        raise UpdateError("The old updater retired the published settings evidence. Do not run host update continue "
                          "or apply. Keep pending edits and recover the complete pre-update snapshot before using "
                          "the first-upgrade installer. Ignore any retry advice below.")
    options, warnings = {}, []
    if intent := record.get("update_intent"):
        options["update_intent"] = intent
        if intent == "software":
            options["published_review"] = record["publication_basis"]
    if record.get("mission_edit"):
        kind = record["mission_edit"].get("kind")
        if kind == "projects":
            from .projects_edit import reviewed_declaration
        elif kind == "settings":
            from .settings_edit import reviewed_declaration
        elif kind == "bot":
            from .bot_edit import reviewed_declaration
        elif kind == "lead":
            from .lead_edit import reviewed_declaration
        elif kind == "off":
            from .off_edit import reviewed_declaration
        else:
            from .mission_edit import reviewed_declaration
        options["declaration_edit"] = reviewed_declaration(package, record)
    elif added_bot(record):
        from .bot_add import approved_declaration
        options["declaration_edit"] = approved_declaration(record)
    paths = _render_paths(store, record, package)
    as_published, was = bool(record.get("require_clean") or _untyped_upgrade(store, record)), None

    def as_it_was(render):
        nonlocal was
        was = render
        if as_published:
            _require_published_inputs(store, record, was, was.account_settings)

    try:
        if files := rewritten_files(store, record, package, paths, as_it_was):
            options["rewritten"] = files
        rendered = render_git_configuration(paths, revision=record["target"], root=store.root, package=package,
                                            validation_warning=warnings.append, **options)
    except ConfigInputChanged as exc:
        # A typed render validates the launch environment before it can
        # return a candidate. There is no worker to report a refusal yet.
        if (isinstance(exc, AccountOverride) and intent == "software"
                and record["before"] != record["target"] and unfinalized_update(record)):
            from .update_operation import block_startup
            block_startup(store, str(exc))
        if exc.needs_yes:
            record["needs_yes"] = True
            store.save(record)
        if not record.get("mission_edit") or not unconsented_candidate(record):
            raise
        raise MissionConflict(str(exc)) from exc
    if as_published and files:
        _require_the_same_files(was, rendered, store.root)
    elif as_published:
        _require_published_inputs(store, record, rendered, account_settings_digest(rendered, package))
    if record["before"] != record["target"] and unfinalized_update(record):
        from .supervision_inventory import Adapter
        from .update_operation import refuse_startup_prompt
        refuse_startup_prompt(store, rendered, record, Adapter(package), incoming=True)
    record["candidate_render"] = rendered.fingerprint
    record["restart_notice"] = {"on": rendered.effects["restart_notice"]}
    if not record.get("mission_edit"):  # a person waits for that edit alone, and the next update says them
        record["render_warnings"] = warnings
    store.save(record)


def _install_connectors(store, record, package):
    """Install the pinned copies the rendered teams' servers start from, keeping a row for each in
    `record["connectors"]` (git_update._install_connectors). npm and uv are the daily job's, found on
    its PATH: the updater's own can hold the managed tools alone."""
    from .active_config import context_from_plan
    from .commands.core import install_for_update
    from .composer import _scheduler_tool_path
    from .config_plan import read_rendered
    from .paths import Paths
    os.environ["PATH"] = _scheduler_tool_path(Paths(store.root, package=package))
    rendered = read_rendered(store.root, record["candidate_render"])
    contexts = [context_from_plan(rendered, fleet, package=package) for fleet in rendered.fleets]
    record["connectors"] = record["connectors"] or {}
    install_for_update([(context.paths, context.fleet) for context in contexts], record["connectors"],
                       lambda: store.save(record))


def _end_with(parent):
    """Stop this stage's own process group once its updater is gone. No signal to the updater's group
    reaches it, so a stuck installer would keep the update lock, and every later update out, for good."""
    while os.getppid() == parent:
        time.sleep(1)
    os.killpg(os.getpid(), signal.SIGKILL)


def _inspect(argv):
    """Read-only entry. Never attach an UpdateStore or run a mutating stage."""
    from .update_plan import summarize

    directory, _, lock, parent, runtime, head, target, inputs, deadline = argv
    installation = read_installation(Path(directory))
    if (os.getppid() != int(parent) or Path(__file__).absolute().parent.parent != installation.source
            or Path(sys.executable).absolute() != installation.environment / "bin/python"):
        raise UpdateError("inspection differs from the installed application")
    state = installation.data_root / "state"
    _verify_inherited_lock(state / "update.lock", int(lock))
    _verify_inherited_lock(state / "runtime-use.lock", int(runtime))
    print(json.dumps(summarize(installation, head, target, None if inputs == "default" else inputs, float(deadline))))
    return 0


def _switches(argv):
    """Read-only entry, like `_inspect`: the switches this checkout's render recorded, against the `.env`
    levels now (config_staging.changed_switches). It takes no lock and names a changed switch's file alone."""
    from .config_plan import read_rendered
    from .config_staging import changed_switches
    from .standalone.resources import get_resources

    directory, _, fingerprint = argv
    installation = read_installation(Path(directory))
    package = get_resources(limit=None, installation=installation, checkout=Path(__file__).absolute().parent.parent)
    print(json.dumps(changed_switches(read_rendered(installation.data_root, fingerprint), package)))
    return 0


def _something_to_do(argv):
    """Read-only entry, like `_switches`: what an update to this installed version would take in, in words, or null
    (nothing_to_do.something_to_do). The updater holds the update lock meanwhile."""
    from .nothing_to_do import something_to_do

    directory, _ = argv
    print(json.dumps(something_to_do(read_installation(Path(directory)).data_root)))
    return 0


def main(argv=None):
    if argv is not None and argv[1:2] == ["something-to-do"]:
        return _something_to_do(argv)
    if argv is not None and argv[1:2] == ["inspect"]:
        return _inspect(argv)
    if argv is not None and argv[1:2] == ["switches"]:
        return _switches(argv)
    parser = argparse.ArgumentParser(description="Private updater application stage")
    parser.add_argument("installation")
    parser.add_argument("stage", choices=["authorize", "observe-notice", "retire-render", "render", "connectors", "prepare", "conversion-check", "check-inputs", "quiesce", "quiet", "publish", "restore"])
    parser.add_argument("lock_fd", type=int)
    parser.add_argument("parent_pid", type=int)
    parser.add_argument("request_id")
    parser.add_argument("runtime_fd", type=int, nargs="?")
    parser.add_argument("--mission-owner", action="store_true")
    parser.add_argument("--settings", action="store_true")
    parser.add_argument("--require-basis", choices=["software", "settings"])
    parser.add_argument("--initialization-scope")
    parser.add_argument("--convert-sealed", action="store_true")
    args = parser.parse_args(argv)
    if args.mission_owner and (args.stage != "authorize" or args.convert_sealed or args.initialization_scope is not None):
        raise UpdateError("invalid mission owner admission")
    if args.settings and (args.stage != "authorize" or args.mission_owner or args.convert_sealed
                          or args.initialization_scope is not None):
        raise UpdateError("a settings review is named only at its operator authorization")
    if args.initialization_scope is not None and args.stage != "authorize":
        raise UpdateError("initialization consent is accepted only at operator authorization")
    if args.convert_sealed and (args.stage != "authorize" or args.initialization_scope is not None):
        raise UpdateError("sealed conversion consent is accepted only at local authorization")
    proposed = (_initialization_scope(json.loads(args.initialization_scope))
                if args.initialization_scope is not None else None)
    installation = read_installation(Path(args.installation))
    if args.stage == "authorize":
        if os.getppid() != args.parent_pid:
            raise UpdateError("operator stage does not belong to updater parent")
        store = UpdateStore(installation)
        _verify_inherited_lock(store.state / "update.lock", args.lock_fd)
        store._fd = args.lock_fd
    else:
        store = UpdateStore.from_parent(installation, fd=args.lock_fd, parent_pid=args.parent_pid,
                                        request_id=args.request_id)
    try:
        record = store.load()
        source = Path(__file__).absolute().parent.parent
        if args.stage in {"render", "connectors"}:
            if (record["phase"] != "prepare" or record.get("finalized", True)
                    or source != Path(record["candidate_source"])):
                raise UpdateError("candidate rendering differs from prepared source")
            _candidate_revision(store, source)
            expected_python = Path(record["candidate_python"])
        elif _first_upgrade_candidate_stage(record, args.stage):
            if (source != store.work / ("candidate-" + record["request_id"])
                    or record.get("candidate_source") != str(source)
                    or _head(installation) != record["before"]):
                raise UpdateError("upgrade differs from its bound predecessor")
            _candidate_revision(store, source)
            expected_python = Path(record["candidate_python"])
        else:
            # A candidate's retirement runs before its cutover, at `before`.
            before = (args.stage in {"prepare", "conversion-check", "check-inputs", "quiesce", "quiet"}
                      or args.stage == "retire-render" and record["phase"] in {"prepare", "quiesce"})
            expected = (_head(installation) if args.stage == "authorize" else
                        record["before"] if before else record["target"])
            if source != installation.source or _head(installation) != expected:
                raise UpdateError("application stage source differs from required Git revision")
            expected_python = installation.environment / "bin/python"
        if Path(sys.executable).absolute() != expected_python:
            raise UpdateError("application stage interpreter differs from prepared environment")
        if args.stage in {"quiet", "publish"}:
            if args.runtime_fd is None:
                raise UpdateError("application stage requires inherited runtime EX")
            _verify_inherited_lock(store.state / "runtime-use.lock", args.runtime_fd)
        from .standalone.resources import get_resources
        if args.stage == "authorize":
            package = get_resources(limit=None, installation=installation)
            print(json.dumps(_authorize(store, installation, package, record, proposed, args)))
            return 0
        if args.stage == "retire-render" and record["phase"] == "prepare":
            _retire_unconsented_render(store)
            return 0
        if args.stage == "retire-render" and record["phase"] == "quiesce":
            _retire_closed_update(store)
            return 0
        from .supervision_inventory import Adapter
        if args.stage == "observe-notice":
            print(json.dumps(_observe_notice(store, record, Adapter(get_resources(limit=None, installation=installation)))))
            return 0
        if args.stage == "retire-render":
            from .update_services import retire_native_parking
            _retire_completed_render(store, Adapter(get_resources(limit=None, installation=installation)),
                                     require_basis=args.require_basis)
            retire_native_parking(store, store.load())
            return 0
        from . import update_operation
        if args.stage == "render":
            _render_candidate(store, record, get_resources(limit=None, installation=installation, checkout=source))
        elif args.stage == "connectors":
            if os.getpgrp() == os.getpid():
                threading.Thread(target=_end_with, args=(args.parent_pid,), daemon=True).start()
            _install_connectors(store, record, get_resources(limit=None, installation=installation, checkout=source))
        elif args.stage == "prepare":
            from .config_plan import read_rendered
            rendered = read_rendered(store.root, record["candidate_render"])
            update_operation.prepare_operation(store, rendered, Adapter(get_resources(limit=None, installation=installation)),
                Path(record["native_install_directory"]), Path(record["host_interpreter"]), record["request_id"],
                initialize=record.get("initialization_scope") is not None)
        elif args.stage == "conversion-check":
            update_operation.check_conversion_before_retirement(store, Adapter(get_resources(limit=None, installation=installation)))
        elif args.stage == "check-inputs":
            adapter = Adapter(get_resources(limit=None, installation=installation))
            if record.get("update_intent"):
                update_operation.verify_prepared_update(store, adapter)
            else:
                update_operation.look_again(store, adapter)
        elif args.stage == "quiesce":
            update_operation.quiesce_operation(store, Adapter(get_resources(limit=None, installation=installation)))
        elif args.stage == "quiet":
            update_operation.assert_operation_quiet(store, Adapter(get_resources(limit=None, installation=installation)))
        elif args.stage == "publish":
            update_operation.publish_operation(store)
        else:
            update_operation.restore_operation(store, Adapter(get_resources(limit=None, installation=installation)))
        return 0
    finally:
        store.__exit__()
        if args.runtime_fd is not None:
            os.close(args.runtime_fd)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (UpdateError, OSError, ValueError, RuntimeError) as exc:
        print(f"update application stage: {exc}", file=sys.stderr)
        raise SystemExit(6)
