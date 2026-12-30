"""One reviewed Linux transition. Invoke with the existing environment and a clean, pinned release checkout."""

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

BOOT = "73339db2b2ecd442ae28a28d3027916200bc89a7"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def changed_resources(directory, entries, git):
    """Walk the original resource inventory, never the draft tree."""
    from claudlobby.config_plan import _digest

    for name, node in entries.items():
        file = directory / name
        if node["kind"] == "directory":
            yield from changed_resources(file, node["entries"], git)
        elif (
            node["kind"] == "file"
            and file.suffix == ".md"
            and file.resolve() == file
            and file.is_file()
            and _digest(file.read_bytes()) != node["sha256"]
        ):
            yield str(file), {"sha256": node["sha256"], "commit": git["commit"]}


def retention_change(packaged, jobs, switches):
    # Another timer can also invoke cleanup. Trust only the verified package commands.
    for name, job in jobs.items():
        if job.get("enroll") is not False:
            require(job.get("script") == packaged[name].get("script"),
                    "Cannot verify custom host job commands. Keep the current installation and pending edits.")
    if (jobs["plane-prune"].get("enroll") is False or switches.get("PLANE_PRUNE_ENABLED") == "0"
            or switches.get("PLANE_PRUNE_SYSTEM_EVENTS_ENABLED") == "1"):
        return None
    return ("Scheduled cleanup will start deleting tool_call and wip_uncommitted events after 30 days. "
            "Only an existing backlog triggers a one-time checked copy. Other events and the ledger stay.")


def review_retention(basis, args):
    if change := basis["event_retention_change"]:
        print(change, flush=True)
        require(not args.apply or args.accept_30_day_event_retention,
                "Keep the current installation. Only add --accept-30-day-event-retention if you approve this change.")


def original(store, rec, current, package):
    from claudlobby import config, config_evidence as evidence, config_staging as staging
    from claudlobby.active_config import context_from_plan, snapshot_from_plan
    from claudlobby.config_plan import _digest, path_state, read_rendered
    from claudlobby.git_update import _FIRST_UPGRADE_PREDECESSOR
    from claudlobby.update_job import observe_restart_notice
    from claudlobby.supervision_inventory import Adapter
    import yaml

    inst = store.installation
    prior = read_rendered(store.root, rec["config_fingerprint"])
    require(
        prior.revision == _FIRST_UPGRADE_PREDECESSOR
        and rec["candidate_config"] == current
        and snapshot_from_plan(
            prior, inst, prior.revision, identities=current["identities"], supervision=current["supervision"]
        )
        == current,
        "No matching committed render",
    )
    require(
        observe_restart_notice(inst, Adapter(package), Path(rec["native_install_directory"])) is False,
        "Cannot confirm previous notice absence",
    )
    prior_root = store.work / ("candidate-" + rec["request_id"])
    require(str(prior_root) == rec["candidate_source"], "Previous source ownership differs")
    system = prior_root / "claudlobby/system.yaml"
    old_defaults = (inst.source / "claudlobby/system.yaml").read_bytes()
    require(
        prior.inputs[str(system)]["state"]["node"]["sha256"] == _digest(old_defaults),
        "Original packaged settings unavailable",
    )
    old = yaml.safe_load(old_defaults)
    shipped = yaml.safe_load(package.system_yaml.read_bytes())
    jobs = old["host"].pop("jobs")
    proposed = shipped["host"].pop("jobs")
    require(
        old == shipped
        and set(proposed) - set(jobs) == {"update-restart-notice"}
        and jobs.keys() <= proposed.keys(),
        "Other package defaults changed",
    )
    times = {"update-restart-notice": None}
    timing_fields = config._HOST_JOB_TIMING_FIELDS
    for name, job in jobs.items():
        if proposed[name] != job:
            require(
                {k: v for k, v in job.items() if k not in timing_fields}
                == {k: v for k, v in proposed[name].items() if k not in timing_fields},
                "Job behavior changed",
            )
            times[name] = {k: v for k, v in job.items() if k in timing_fields}
    policy = config.host_override_path()
    require(path_state(policy, source=True) == prior.inputs[str(policy)]["state"], "Host policy changed")
    text = policy.read_text() if policy.exists() else ""
    host_jobs = config._apply_host_override(jobs, policy, override=config._parse_host_override(policy, text))
    contexts = [context_from_plan(prior, fleet, package=package) for fleet in sorted(prior.fleets)]
    changes = {row.target: row for row in prior.changes}
    tiers, resources = {}, {}
    for c in contexts:
        paths = c.paths
        levels = staging._tiers(paths, c.fleet.name, map(paths.bot_runtime, c.fleet.bots))
        tiers[c.fleet.name] = [(t.tier, str(t.path)) for t in levels]
        library = paths.overlay_library
        entries = (
            prior.inputs[str(library)]["state"]["node"].get("entries", {}).get("resources", {}).get("entries", {})
        )
        git = json.loads(prior.content(changes[str(paths.runtime / "composed.json")]))["git"]
        resources.update(changed_resources(library / "resources", entries, git))
    tiers[""] = [(t.tier, str(t.path)) for t in staging._tiers(contexts[0].paths)]

    # The old proof is calculated from the old render, including its actual emitted
    # flags, connector files and switch selections. Its package path is now retired.
    class Blobs:
        def __getitem__(self, key):
            return prior.blob(key)

    data = SimpleNamespace(
        root=store.root, effects=dict(prior.effects), changes=changes, inputs=prior.inputs, contents=Blobs()
    )
    # Earlier renders record the published link. Capture what that exact
    # live link points to now, as the compositor does for mutable directories.
    from claudlobby.installation import mount_destination

    mounts = {}
    for context in contexts:
        for bot, spec in context.fleet.bots.items():
            for name in spec.mounts:
                link = context.paths.bot_runtime(bot) / "mounts" / name
                expected = changes[str(link)].after
                require(
                    expected["kind"] == "symlink" and link.is_symlink() and os.readlink(link) == expected["target"],
                    "Published mount changed",
                )
                target = expected["target"]
                mounts[target] = mount_destination(Path(target))
                require(mounts[target] is not None, "Unknown mount destination")
    data.effects["mount_sources"] = mounts
    proof = evidence.settings_proof(data, contexts, replace(package, system_yaml=system), host_jobs, tiers)
    data.inputs = {p: v for p, v in prior.inputs.items() if not Path(p).is_relative_to(prior_root)}
    declarations = {d["path"] for pair in prior.effects["fleet_sources"].values() for d in pair.values()}
    proof["inputs"] = evidence._input_digest(data, package, declarations)
    evidence.compare_settings(proof, proof, require_same=True, revision=prior.revision)
    return dict(
        revision=prior.revision,
        publication=current["fingerprint"],
        render=prior.fingerprint,
        settings=proof,
        restart_notice=False,
        request_id=rec["request_id"],
        host_defaults=times,
        event_retention_change=retention_change(jobs, host_jobs, prior.effects["switches"]["host"]),
        resources=resources,
        account_settings=evidence.account_settings_digest(prior, package),
    )


def require_release(source, target):
    """Inspect the checkout that supplies this script and the imported application."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_REPLACE_OBJECTS"] = "1"

    def git(*words):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", source, *words], env=env
        )

    require(
        Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))) == source
        and git("rev-parse", "HEAD").decode().strip() == target
        and not git("status", "--porcelain", "--ignored"),
        "Need the exact clean release checkout",
    )
    # The updater is copied outside the checkout. Verify the actual bytes against the reviewed object.
    updater = source / "claudlobby/git_update.py"
    expected = git("cat-file", "blob", f"{target}:claudlobby/git_update.py")
    require(not updater.is_symlink() and updater.read_bytes() == expected, "Updater differs from the reviewed release")
    return expected


def verify_closed_worker(store, rec, request, target, adapter):
    """Reconcile a failed unit after the original request finished closing. Never start a worker."""
    from claudlobby import git_update as u
    from claudlobby.update_job import observe_restart_notice

    closed = u._read_closed(store.state, request) or {}
    require(
        closed.get("stands") == rec["request_id"] and closed.get("target") == target
        and closed.get("update_intent") == "software" and closed.get("first_worker") == rec["updater_job"]
        and type(closed.get("first_attempt")) is int
        and rec.get("first_worker_refusal") == {"request_id": request, "attempt": closed["first_attempt"]}
        and (closed.get("refused") or closed.get("by_itself")) and u._can_verify_completion(rec),
        "No matching first-upgrade refusal for this installation and release",
    )
    observed = u._observe_progress(store, rec)
    require(
        observed["state"] == "failed" and observed["repeated"]
        and u.progress_view(rec, observed, u._point())["next"] == "continue"
        and observe_restart_notice(store.installation, adapter, Path(rec["native_install_directory"])) is False
        and u._original_worker(store, rec)[-1]["state"] == "failed",
        "Cannot verify the failed worker and the previous installation",
    )
    print(u._record_verified_completion(store, rec)["message"])


def main():
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("installation", type=Path)
    p.add_argument("target")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--accept-30-day-event-retention", action="store_true",
                   help="accept the disclosed event cleanup change for this first upgrade")
    p.add_argument("--resume", metavar="REQUEST", help="resume preparation or verify a closed first-upgrade worker")
    args = p.parse_args()
    if not sys.flags.isolated or not sys.dont_write_bytecode or sys.platform != "linux":
        p.error("Use the installed Linux environment with -IB")
    source = Path(__file__).resolve(strict=True).parents[1]
    require_release(source, args.target)
    sys.path.insert(0, str(source))
    from claudlobby import installation, git_update as u, config_staging as staging
    from claudlobby.active_config import read_current_config
    from claudlobby.resources import get_resources
    from claudlobby.config_plan import ConfigPlanBuilder
    from claudlobby.update_entry import _render_paths

    predecessor = u._FIRST_UPGRADE_PREDECESSOR
    inst = installation.read_installation(args.installation)
    os.environ["CLAUDLOBBY_INSTALLATION"] = str(inst.directory)
    require(Path(sys.executable) == inst.environment / "bin/python", "Use this installation's interpreter")
    package = get_resources(installation=inst, checkout=source, limit=None)
    with u.UpdateStore(inst) as store:
        rec = store.load()
        if args.resume and not u.healthy_done(rec):
            u._require_expected_request(rec, args.resume, store.state)
            require(
                args.apply
                and rec.get("update_intent") == "software"
                and rec["before"] == predecessor
                and rec["target"] == args.target
                and u._head(inst) == predecessor
                and rec["phase"] in {"prepare", "quiesce"}
                and not rec.get("job_dispatch")
                and not rec.get("job_support"),
                "Inspect the original request and worker before continuing",
            )
            auth = u._authorize_operator(store)
            u._source_receipt(inst, expected=rec["source_receipt"])
            request = u._prepare_update_locked(store, expected_request_id=args.resume)
        else:
            require(
                u.healthy_done(rec) and rec["target"] == predecessor and u._head(inst) == predecessor,
                "Use the original completed installation",
            )
            auth = u._authorize_operator(store)
            current = read_current_config(store.root, installation=inst, revision=predecessor)
            auth["publication"] = current["fingerprint"]
            if args.resume:
                require(args.apply and rec.get("render_retirement"), "Inspect the original request before continuing")
            else:
                u._require_previous_worker(store, rec, verify_notice=False)
            u._installed_software(store, rec, auth, first_updater=source / "claudlobby/git_update.py")
            receipt = u.prepared_source(inst)
            require(
                receipt["ref"] == receipt["revision"] == BOOT and u._OWN_SOURCE.fullmatch(receipt["remote"]),
                "Unexpected prepared source",
            )
            u._source_receipt(inst)
            require(u._fetch_prepared_target(inst, args.target) == args.target, "Target differs")
            u._require_fast_forward(inst, predecessor, args.target)
            require(
                u._lock_bytes(inst, predecessor, "requirements-runtime.lock")
                == u._lock_bytes(inst, args.target, "requirements-runtime.lock"),
                "Dependency lock changed",
            )
            if rec.get("render_retirement"):
                basis = rec.get("retired_basis") or {}
                require(
                    basis.get("publication") == current["fingerprint"]
                    and basis.get("revision") == predecessor
                    and basis.get("render") == rec["config_fingerprint"]
                    and basis.get("request_id") == rec["request_id"]
                    and rec["render_retirement"]["fingerprint"] == basis["render"],
                    "The original settings cannot be verified after retirement",
                )
                if args.resume:
                    from claudlobby.supervision_inventory import Adapter

                    return verify_closed_worker(store, rec, args.resume, args.target, Adapter(package))
            else:
                basis = original(store, rec, current, package)
            paths = _render_paths(store, {}, package)
            preview = ConfigPlanBuilder(store.root, effects={})
            staging._render_configuration(
                paths,
                preview,
                root=store.root,
                package=package,
                log=lambda *a: None,
                validation_warning=None,
                declaration_edit=None,
                published_review=basis,
                update_intent="software",
            )
            review_retention(basis, args)
            print(
                "Verified published team settings, schedules, source and previous worker. Dispatch approval is checked at apply.",
                "Published resources restored:",
                len(basis["resources"]),
                flush=True,
            )
            if not args.apply:
                return
            # Even an undispatched review must be continued by a reader that understands it.
            require_release(source, args.target)
            installation.install_updater(inst, interpreter=Path(auth["interpreter"]))
            rec["retired_basis"] = basis
            store.save(rec)
            request = u._prepare_update_locked(store, target=args.target, update_intent="software")
        if args.resume:
            u._require_expected_request(request, args.resume, store.state)
        require(
            request["before"] == predecessor
            and request["target"] == args.target
            and request["update_intent"] == "software",
            "Original request changed",
        )
        print("Prepared", request["request_id"], request["phase"], flush=True)
        require(
            request.get("finalized")
            and request["phase"] == "quiesce"
            and not request.get("awaiting_review")
            and not request.get("job_dispatch"),
            "Review the pending request before dispatch",
        )
        u._application_stage(store, "check-inputs")
        u._check_dispatch_decision(store, request)
        reviewed = require_release(source, args.target)
        updater = u._plain(inst.bin / "claudlobby-update")
        expected = f"#!{auth['interpreter']}\n".encode() + reviewed
        require(
            os.access(updater, os.X_OK) and updater.read_bytes() == expected,
            "The first-upgrade worker changed. Inspect the original request.",
        )
    outcome = u.apply_or_continue(inst, expected_request_id=request["request_id"])
    state = outcome["update"]
    print(
        "Request",
        state["request_id"],
        "phase",
        state["phase"],
        "worker",
        (state.get("job_dispatch") or {}).get("state", "unknown"),
        flush=True,
    )
    print("Follow with claudlobby host update status --progress --expected-request", state["request_id"])


if __name__ == "__main__":
    main()
