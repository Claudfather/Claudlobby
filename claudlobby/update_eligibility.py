"""Release engineering only: reject unsafe first hops without invoking a legacy updater.

Run the reviewed checker from outside the installation with isolated Python
(-I -B). Only the two studied predecessors have a diagnostic here. Neither
offers a verified check of native intent through the quiesce save. Nothing
in this module admits a release pair, emits consent or creates host state.
"""

import argparse
import json
import logging
import os
from pathlib import Path
import platform
import subprocess
import time

from . import git_update, update_plan
from .installation import read_installation
from .operation_context import is_generated_caller
from .supervision_inventory import read_bounded_regular


# Diagnostic coverage only. A later release must qualify each exact pair,
# platform and operating envelope independently before offering an upgrade.
_STUDIED = {
    "44544b8007dc5982ae66e534d2fdff34a777cbf4",
    "94e7ff921d3c5706b7d97928359b3f2e317bb8ea",
}
_ORIGIN = "https://github.com/Claudfather/Claudlobby.git"


def _entry_matches(installation, receipt):
    """Both independent installed entries must still belong to the same source."""
    python = receipt["interpreter"]
    executable = Path(python)
    _, binary = read_bounded_regular(executable, 64 * 1024 * 1024)
    if not os.access(executable, os.X_OK) or git_update._digest(binary) != receipt["interpreter_sha256"]:
        return False
    entries = ((installation.cli, "installation.py"),
               (installation.bin / "claudlobby-update", "git_update.py"))
    for path, module in entries:
        info, entry = read_bounded_regular(git_update._plain(path), 2 * 1024 * 1024)
        source = git_update._plain(installation.source / "claudlobby" / module)
        _, code = read_bounded_regular(source, 2 * 1024 * 1024)
        if (info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022
                or not os.access(path, os.X_OK) or entry != f"#!{python}\n".encode() + code):
            return False
    return True


def _first_blocker(installation, head, bridge, writer, deadline):
    if head not in _STUDIED or platform.system() not in {"Linux", "Darwin"}:
        return "unreviewed_predecessor"
    receipt = git_update.prepared_source(installation)
    if receipt["remote"] != _ORIGIN or receipt["ref"] not in {"refs/heads/main", "main", receipt["revision"]}:
        return "unreviewed_source"
    if not _entry_matches(installation, receipt):
        return "entry_mismatch"

    # Neither predecessor offers batched caller checks or launchd reads.
    # Use both full operator reads with their original single-unit verbs.
    report = update_plan.summarize(installation, head, bridge, None, deadline, legacy_supervisor=True)
    if report.get("current") != head or report.get("target") != bridge:
        for reason in ("open_request", "operator_required", "operator_evidence_unavailable",
                       "observation_changed", "source_changed"):
            if report.get("blockers") == [reason]:
                return reason
        return "inspection_unavailable"
    # Forecasts always report these later gates. None is treated as positive
    # evidence. The old coordinator already fails an earlier feasibility gate.
    later = {"remote_provenance_unverified", "effective_settings_unknown", "candidate_effects_unknown"}
    for reason in report["blockers"]:
        if reason not in later:
            return reason
    record = git_update.read_update(installation)
    if not git_update.healthy_done(record) or record["target"] != head or record.get("render_retirement"):
        return "previous_completion_unverified"
    if head == bridge or report["availability"] != "local" or report["dependency_lock"] != "unchanged":
        return "bridge_incompatible"
    if writer == bridge:
        return "writer_path_unverified"
    availability, lock, blockers = update_plan.inspect_target(installation, bridge, writer, deadline)
    if availability != "local" or lock != "unchanged" or blockers:
        return "writer_path_unverified"
    # In both studied versions, the last target callback precedes observation
    # of the actual restart roster. Even a completely clean checkout must stop.
    if not _entry_matches(installation, receipt):
        return "observation_changed"
    return "native_intent_unverified"


def _screen(directory, bridge, writer):
    if is_generated_caller():
        return "operator_required"
    deadline = time.monotonic() + git_update._PLAN_SECONDS
    installation = read_installation(directory)
    state = installation.data_root / "state"
    with (git_update._inspection_lock(state / "update.lock"),
          git_update._inspection_lock(state / "runtime-use.lock")):
        stamps = update_plan._stamps(installation)
        head = installation.preflight(_inspection_deadline=deadline)
        reason = _first_blocker(installation, head, bridge, writer, deadline)
        installation.preflight(expected_revision=head, _inspection_deadline=deadline)
        if stamps != update_plan._stamps(installation):
            return "observation_changed"
        git_update._remaining(deadline)
        return reason


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("installation", type=Path)
    parser.add_argument("bridge")
    parser.add_argument("writer")
    args = parser.parse_args(argv)
    if not args.installation.is_absolute() or not all(
            git_update._COMMIT.fullmatch(value) for value in (args.bridge, args.writer)):
        parser.error("supply one absolute installation directory and two full commit IDs")
    # The standalone process parses private declarations before native
    # operator verification. Even deprecation warnings may name a bot.
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with git_update._plan_deadline():
            reason = _screen(args.installation, args.bridge, args.writer)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        reason = "inspection_unavailable"
    finally:
        logging.disable(previous)
    action = "inspect_original_request" if reason == "open_request" else "leave_unchanged"
    print(json.dumps({"schema": "transition-check/v1", "decision": "hold", "reason": reason,
                      "next": action, "invoked": False}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
