"""Native maintenance for the current UpdateStore, without another journal.

The coordinator owns save proof, phase order, exclusive maintenance and committed
configuration. Pending native effects are observed on retry, never resent. The one
exception is what was asked for together with others (``_ASKED_TOGETHER``): that is asked
for once more, for its unit alone.
"""
from __future__ import annotations

import base64
from copy import copy
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import stat
import subprocess
import tempfile
import time

from . import first_use
from .config_units import current_git_declarations, staged_git_declarations
from .git_update import UpdateError, _sync, healthy_done, own_setting, record_coverage, this_run
from .supervision_inventory import (
    FileSnapshot, InventoryError, UnobservableLoadedJobs, collect_enrollment, is_unit_template, read_observed, validate_darwin_unit,
    _environment, _darwin_source, _catalog, _wanted_by, _enablement,
)
from .standalone.supervisor import Caller
from .standalone.supervision_runtime import (_call, observe_unit_state, assert_quiescent, assert_native_absent, unit_start_budget,
                                  assert_private_endpoint_quiet, RuntimeEvidenceError)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def consumer_scope(rows):
    """Consent binds immutable intent, never mutable progress."""
    return {row["target"]: _hash(row) for row in rows}


def bind_native_parking(rows, request_id, *, frozen_scope=None):
    """Keep legacy scope on resume; bind newly frozen Linux parking to its owner."""
    if frozen_scope is not None and consumer_scope(rows) == frozen_scope:
        return rows
    return [dict(row, parking_request=request_id) if row.get("manager") == "Linux"
            and row.get("installed") else row for row in rows]


def _bots_taken_out(old_snapshot, candidate_snapshot, candidate, gone):
    """The refusal when a bot is gone whose team is still here; empty for anything else. ``gone`` is each
    removed unit's committed (team, bot). The bot's own timers leave with it, and name no bot. A unit that is
    gone for another reason is told once the bot is back."""
    kept = {row[2:4] for row in candidate.values()}
    bots = sorted((fleet, bot) for fleet, bot in set(gone.values()) - kept
                  if bot is not None and fleet in candidate_snapshot.get("fleets", {}))
    if not bots:
        return ""
    files = {}
    for fleet, bot in bots:
        files.setdefault(old_snapshot["fleets"][fleet]["manifest"], []).append(bot)
    one = len(bots) == 1
    told = " ".join(f"{', '.join(names)} {'was' if len(names) == 1 else 'were'} taken out of {path}."
                    for path, names in files.items())
    return (f"{told} Taking a bot out isn't supported yet. Put {'it' if one else 'them'} back. "
            f"To leave {'it' if one else 'one'} down, use bot stop.")


def validate_candidate_consumers(old_snapshot, candidate_snapshot, manager, *, baseline=None, leaves=None):
    """Reject unsupported roster or placement changes before maintenance. ``leaves``: the one bot, as (team, bot), that an
    approved change takes off its team."""
    if manager not in {"Linux", "Darwin"}:
        raise UpdateError("unsupported supervision platform")
    if old_snapshot is not None and any(old_snapshot.get(key) != candidate_snapshot.get(key)
           for key in ("installation", "data_root")):
        raise UpdateError("candidate consumer installation differs")
    def bindings(units):
        rows = [row for row in units if row["platform"] == manager]
        result = {}
        for row in rows:
            source = row["source"]
            if source in result:
                raise UpdateError("duplicate candidate consumer source")
            result[source] = (row["working_directory"], row["scope"], row.get("fleet"),
                              row.get("bot"), row.get("service"))
        return result
    old = bindings(baseline.units) if baseline is not None else (bindings(old_snapshot['units']) if old_snapshot is not None else {})
    candidate = bindings(candidate_snapshot['units'])
    if baseline is not None:
        old_enroll = {row["source"]: row["enroll"] for row in baseline.units if row["platform"] == manager}
        new_enroll = {row["source"]: row["enroll"] for row in candidate_snapshot["units"] if row["platform"] == manager}
        if old_enroll != new_enroll:
            raise UpdateError("sealed conversion must preserve native enrollment policy")
    if baseline is not None and (baseline.manager != manager or set(old) != set(candidate)):
        raise UpdateError('sealed conversion must preserve the exact native consumer roster')
    gone = {source: old[source][2:4] for source in set(old) - set(candidate)}
    # The sweep or a briefing slot that left the file of a team that stays is turned off (`_follow_switches`).
    removed = sorted(Path(source).name for source in gone if (old[source][1], *gone[source]) != ("bot", *(leaves or ())) and not (
        baseline is None and old[source][1] == "fleet" and own_setting(source)
        and gone[source][0] in candidate_snapshot.get("fleets", {})))
    if removed:
        if baseline is None and (by_hand := _bots_taken_out(old_snapshot, candidate_snapshot, candidate, gone)):
            raise UpdateError(by_hand)
        from .config import HOST_OVERRIDE_ENV
        named = ", ".join(removed[:10]) + (f" and {len(removed) - 10} more" if len(removed) > 10 else "")
        # The units by name, and one likely cause for a host job: a job armed only
        # by this computer's host policy leaves the render when that file is not selected.
        raise UpdateError(f"candidate removes native consumers; removal is unsupported in this update: {named}; "
                          f"if a listed unit is a host job armed only by this computer's host policy, check "
                          f"that {HOST_OVERRIDE_ENV} names that file")
    if any(old[key] != candidate[key] for key in set(old) & set(candidate)):
        raise UpdateError("candidate relocates or rebinds a retained native consumer")
    names = [Path(source).name for source in candidate]
    if len(names) != len(set(names)):
        raise UpdateError("candidate native names collide")


def fleet_update_pauses(record, installation, stamp, fleet, *, include_recorder):
    """Select only unchanged, published monitors with complete pause observations."""
    from datetime import datetime, timezone
    from .active_config import _fingerprint
    from .git_update import closed_update_pauses, _point, _unit_done
    from .supervision_inventory import _target

    if not record or not record.get("coverage"):
        return ()
    snapshot = record["candidate_config"]
    # The record's top-level fingerprint describes the render, not config.json.
    if (record["target"] != stamp.source_revision or snapshot["revision"] != stamp.source_revision
            or snapshot["fingerprint"] != stamp.config_fingerprint
            or fleet not in snapshot["fleets"]):
        return ()
    closed = closed_update_pauses(record, _point())
    if not closed or _fingerprint(snapshot) != stamp.config_fingerprint:
        return ()
    placement = snapshot["supervision"]
    linux = placement["manager"] == "Linux"

    def unchanged(unit):
        source = Path(unit["source"])
        key = _target(placement["manager"], placement["domain"], source)
        progress = record["consumers"][key]
        intent = progress["intent"]
        # A replacement job can occupy the same path. Verify the frozen
        # before-image as well as the published command and restored bytes.
        if (intent["manager"] == placement["manager"] and intent["phase"] == unit["phase"]
                and unit["enroll"] and len(intent["installed"]) == 1
                and intent["installed"][0]["path"] == str(Path(placement["directory"]) / source.name)
                and _unit_done(progress, "restore")
                and all(intent["declaration"][field] == unit[field]
                        for field in ("source", "scope", "fleet", "bot", "service", "working_directory"))
                and progress.get("publication_complete") is True
                and intent["generated"]["sha256"] == intent["installed"][0]["sha256"]
                == unit["sha256"] == progress["publication"]):
            return key

    units = {item["source"]: item for item in snapshot["units"] if item["platform"] == placement["manager"]}
    intervals = []
    for unit in units.values():
        admission = unit["admission"]
        if not admission:
            continue
        if (unit["scope"] == "fleet" and unit["fleet"] == fleet and unit["phase"] == "producers"
                and admission["mode"] == "oneshot"
                and admission["command"] == [str(installation.native / "keepalive-all.sh"), fleet]):
            if linux:
                timer = units.get(str(Path(unit["source"]).with_suffix(".timer")))
                if not timer or timer["service"] != Path(unit["source"]).name or not unchanged(unit):
                    continue
                unit = timer
        elif not (include_recorder and unit["scope"] == "host" and unit["phase"] == "ingest"
                  and admission["mode"] == "exec" and "PLANE_SOCKET" not in unit["environment"]
                  and admission["command"] == [str(installation.cli), "--root", str(installation.data_root),
                                               "plane", "serve"]):
            continue
        key = unchanged(unit)
        if key in closed:
            start, end = closed[key]
            intervals.append((datetime.fromtimestamp(start, timezone.utc), datetime.fromtimestamp(end, timezone.utc)))
    return tuple(intervals)


def _content(snapshot):
    return base64.b64decode(snapshot["content"]["base64"], validate=True)


def _check(snapshot):
    actual = FileSnapshot.read(Path(snapshot["path"]))
    if (actual.resolved != snapshot["resolved"] or actual.mode != snapshot["mode"]
            or actual.link != snapshot["link"] or actual.sha256 != snapshot["sha256"]
            or actual.content != _content(snapshot)):
        raise UpdateError(f"native definition changed: {snapshot['path']}")


def _check_generated(row):
    """The published file is still the frozen one, or still missing where the preparation found it so."""
    if not row.get("puts_back") or os.path.lexists(row["generated"]["path"]):
        _check(row["generated"])


def _enabling_links(installed):
    """Every link that has systemd start this unit by its name. It can dangle, and glob() alone skips a link that does."""
    return [link for folder in sorted(installed.parent.glob("*.wants"))
            if os.path.lexists(link := folder / installed.name)]


def _assert_no_earlier_link(installed):
    if links := _enabling_links(installed):
        raise UpdateError(f"{installed.stem} is turned on in the team's file, but a link from its earlier "
                          f"install is still there. Remove {links[0]}, then run systemctl --user daemon-reload")


def _follow_switches(rows, current, candidate, adapter, directory, staged, paired, manager):
    """Mark each team job whose switch in the team's file this update carries out: `switch` on its rows.

    "off" goes by what the file says now, and takes in a job somebody paused. So it does for the sweep or a briefing slot
    that the candidate no longer has. "on" goes by the change from off to on, so a job removed by hand stays removed; it
    becomes a row of the kind that a new job has, after one look at its units (``_new_look``). "paused" and "held" are a
    change to on that this computer holds back: by a pause, or because the job is there and its schedule is off. A job is
    a service and its timer on Linux: they are decided together.
    """
    before, now = ({unit["source"]: unit["enroll"] for unit in snapshot["units"] if unit["platform"] == manager}
                   for snapshot in (current, candidate))
    jobs = {}
    for index, row in enumerate(rows):
        declaration = row["declaration"]
        if (row.get("kind") != "added" and declaration["scope"] == "fleet" and not declaration.get("bot")
                and not is_unit_template(row["target"])):
            jobs.setdefault(Path(declaration["source"]).with_suffix(""), []).append(index)
    for units in jobs.values():
        sources = [rows[index]["declaration"]["source"] for index in units]
        if not any(now.get(source) for source in sources):
            for index in units:
                if rows[index]["installed"] or rows[index].get("preserved_mask"):
                    rows[index]["switch"] = "off"
        elif any(before[source] for source in sources):
            continue
        elif paused := [index for index in units if rows[index].get("preserved_mask")]:
            for index in paused:
                rows[index]["switch"] = "paused"
        else:
            look = _new_look([directory / Path(source).name for index, source in zip(units, sources)
                              if not rows[index]["installed"]], manager, adapter)
            for index, source in zip(units, sources):
                row, installed = rows[index], directory / Path(source).name
                if row["installed"]:
                    if (row["saved_native"] != "enabled loaded active" if installed.suffix == ".timer"
                            else manager == "Darwin" and " unloaded " in row["saved_native"]):
                        row["switch"] = "held"
                else:
                    _assert_no_earlier_link(installed)
                    rows[index] = {**_freeze_added(candidate, look, directory, *staged[source], paired),
                                   "switch": "on"}


def read_whole_inventory(read):
    """``read()``, a whole inventory of this computer's units, read again as the operator check is
    (``read_observed``). A refusal that stands because a loaded job could not be asked says so plainly."""
    reads = 0

    def counted():
        nonlocal reads
        reads += 1
        return read()
    try:
        return read_observed(counted)
    except UnobservableLoadedJobs as exc:
        raise UpdateError(f"{reads} checks met a job that is listed, but could not be asked whose it is. On a Mac "
                          f"this can last while Spotlight indexes: try again in a moment. {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"this computer's service manager gave no answer within {exc.timeout:g} seconds; "
                          "the computer may be very busy: try again in a moment") from exc


def _in_groups(adapter):
    """*adapter* for one whole read. A Mac's jobs are asked about in groups, as the operator check does: under a
    second for hundreds of jobs, where one by one takes ten and more of them come and go meanwhile."""
    if platform.system() != "Darwin" or not hasattr(adapter, "one_pass"):
        return adapter
    adapter = copy(adapter)
    adapter.batch_launchd = True
    return adapter.one_pass(adapter.catalog())


def _host_service(row):
    """One of the computer's own services that systemd keeps running, such as the recorder."""
    return (row["manager"] == "Linux" and row["declaration"]["scope"] == "host" and row["target"].endswith(".service")
            and not row["scheduled"] and not row["bot_binding"])


def _cannot_pause(row):
    """Whether the stop would refuse this unit: it takes one that runs or one that is stopped, and no other. Of a bot
    its session has to say which: while it starts, or keeps failing to, the service manager can call it active."""
    return (row["disposition"] == "unknown" or bool(row["installed"]) and row["restore_native"] is not None
            and row["restore_native"].split()[2] not in ("active", "inactive"))


def _pause_refusal(rows, *, converts=False):
    """What a person reads. Whoever calls the preparation adds the command that goes on."""
    if converts:  # An older update that was cut off can have stopped some of them, and its way to start them is another.
        names = [f"the bot {row['declaration']['bot']}" if row["declaration"]["bot"] else row["target"].rsplit("/", 1)[-1]
                 for row in rows]
        return UpdateError("This older installation can't be converted while it is not clear whether these run or are stopped: "
                           f"{', '.join(names)}. The conversion itself has stopped nothing.")
    words = []
    for row in rows:
        state, key, declaration = row["restore_native"].split()[2], row["target"].rsplit("/", 1)[-1], row["declaration"]
        name, bot, linux = key, declaration["bot"], row["manager"] == "Linux"
        start, stop = f"systemctl --user restart {key}", f"systemctl --user stop {key}" if linux else ""
        if state == "failed":
            stop = f"systemctl --user reset-failed {key}"
        if bot:
            state = "unclear" if state in ("active", "inactive") else state
            name, command = f"The bot {bot}", f"claudlobby --fleet {declaration['fleet']} bot"
            start, stop = f"{command} start {bot}", f"{command} stop {bot} --now"
        off = f" To leave it off instead, run {stop}. The update then leaves it off too." if stop else ""
        words.append({
            "unclear": f"{name} is not ready, and the update can't tell whether it runs. It may still be starting: wait a "
                       f"moment. If it stays that way, look at why.{off}",
            "activating": f"{name} is starting, or keeps failing to start. Wait a moment. If it stays that way, look at "
                          f"why it stops.{off}" if linux else
                          f"{name} keeps stopping and being started again. Look at why it stops.{off}",
            "deactivating": f"{name} is stopping right now. Wait a moment.",
            "failed": f"{name} has failed and was given up. Look at why, and start it again with {start}.{off}",
        }.get(state, f'{name} is in a state this update does not know ("{state}").'))
    return UpdateError(f"Nothing was stopped or changed. {' '.join(words)}")


def freeze_service_intent(current_snapshot, adapter, install_directory, *, candidate_snapshot=None, rendered=None, baseline=None,
                          _second_look=False, leaves=None):
    """Freeze complete current declarations and actual native disposition. ``leaves`` as for ``validate_candidate_consumers``:
    the row of that bot is among them."""
    install_directory = Path(install_directory)
    if not install_directory.is_absolute() or install_directory.resolve() != install_directory:
        raise UpdateError("native install directory must be absolute and unredirected")
    manager = platform.system()
    if baseline is not None:
        if current_snapshot is not None or baseline.install_directory != install_directory or baseline.manager != manager:
            raise UpdateError('sealed conversion native placement differs')
        observed_manager, observed_domain, _, _, _ = _catalog(adapter.catalog())
        if (observed_manager, observed_domain) != (baseline.manager, baseline.domain):
            raise UpdateError("sealed conversion requires its original native manager domain")
        inventory = read_whole_inventory(lambda: collect_enrollment(
            baseline.root, baseline.declarations, adapter=adapter, historical_release=baseline.release,
            **({"historical_parked": baseline.parked} if getattr(baseline, "parked", None) else {})).require_complete())
        rows = inventory.payload()['units']
        expected = {str(item.source): next((entry["target"] for entry in baseline.placements
                    if entry["source"] == str(item.source)),
                    baseline.domain + "/" + item.source.stem if manager == "Darwin" else item.source.name)
                    for item in baseline.declarations}
        observed = {row["declaration"]["source"]: row["target"] for row in rows}
        if expected != observed:
            raise UpdateError("sealed conversion inventory differs from historical native targets")
    elif current_snapshot is None:
        if candidate_snapshot is None or rendered is None:
            raise UpdateError("initial native preparation requires exact candidate render")
        rows = []
    else:
        # Only the render of `config apply` writes a missing file again. Every other update refuses for it.
        # A file with no copy left that the render doesn't have either needs nothing here, so it has no row.
        absent = {} if rendered is not None and rendered.effects.get("update_intent") == "settings" else None
        declarations = current_git_declarations(current_snapshot, manager, absent)
        if absent:
            again = {str(declaration.source): content for declaration, _, content
                     in staged_git_declarations(candidate_snapshot, rendered, manager)}
            absent = {source: replace(file, content=again.get(source)) for source, file in absent.items()}
        inventory = read_whole_inventory(lambda: collect_enrollment(
            Path(current_snapshot["data_root"]), declarations, adapter=_in_groups(adapter), absent=absent).require_complete())
        rows = inventory.payload()["units"]
        for row in rows:
            if row["declaration"]["source"] in (absent or ()):
                row["puts_back"] = True
    scheduled = {row["declaration"]["service"] for row in rows
                 if row["target"].endswith(".timer")}
    for row in rows:
        if any(Path(node["path"]).parent != install_directory for node in row["installed"]):
            raise UpdateError("observed native definition differs from install directory")
        props = dict(row["properties"])
        parked = next((value for value in getattr(baseline, "parked", {}).values()
                       if value["target"] == row["target"]), None)
        masked = (manager == "Linux" and props.get("UnitFileState") == "masked-runtime"
                  and props.get("LoadState") == "masked" and props.get("ActiveState") in {"inactive", "failed"})
        previous = dict(parked["properties"]) if parked is not None else {}
        # A completed old producer pause owns this transient mask. Restore its
        # original enrollment/activity; quiet bots retain their observed pause.
        resume_producer = (masked and parked is not None and parked["phase"] == "producers"
            and row["declaration"]["scope"] != "bot" and bool(parked.get("paused_native"))
            and previous.get("UnitFileState") in {"enabled", "enabled-runtime", "disabled", "static"}
            and previous.get("LoadState") == "loaded")
        if resume_producer and (previous.get("ActiveState") not in
                ({"active", "activating", "inactive", "failed"} if row["target"] in scheduled else {"active", "inactive"})):
            raise UpdateError("original producer activity has no supported restoration intent")
        if masked and not resume_producer:
            masks = [node for node in inventory.payload()["observed_files"]
                     if Path(node["path"]).name == row["target"] and node["link"] == "/dev/null"]
            if len(masks) != 1 or row["installed"]:
                raise UpdateError("quiet masked consumer lacks exact runtime mask evidence")
            row["preserved_mask"] = {"snapshot": masks[0], "installed_path": str(install_directory / row["target"])}
        elif parked is not None:
            if row["installed"]:
                raise UpdateError("parked consumer unexpectedly has an installed definition")
            row["installed"] = [parked["snapshot"]]
            row["legacy_parked"] = parked
        row["manager"] = manager
        row["scheduled"] = row["target"] in scheduled
        if manager == "Darwin":
            # Parse the plist itself: the binding parser normalizes only identity.
            import plistlib
            plist = plistlib.loads(_content(row["generated"]))
            row["scheduled"] = any(key in plist for key in ("StartCalendarInterval", "StartInterval"))
        row["saved_native"] = None if is_unit_template(row["target"]) else " ".join(("not-found" if key == "UnitFileState" and props["LoadState"] == "not-found"
                                        else props[key]) for key in ("UnitFileState", "LoadState", "ActiveState"))
        row["restore_native"] = row["saved_native"]
        if parked is not None and not is_unit_template(row["target"]):
            if resume_producer:
                row["restore_native"] = " ".join(previous[key] for key in ("UnitFileState", "LoadState", "ActiveState"))
            elif not masked:
                row["restore_native"] = " ".join(previous[key] for key in ("UnitFileState", "LoadState")) + " " + props["ActiveState"]
        if row["scheduled"] and manager == "Linux":
            row["restore_native"] = " ".join(row["restore_native"].split()[:2] + ["inactive"])
        row["defer_native_load"] = (manager == "Darwin" and not row["scheduled"]
            and props.get("LoadState") == "loaded" and props.get("ActiveState") == "inactive"
            and bool(plist.get("RunAtLoad") or plist.get("KeepAlive")))
        row["bot_binding"] = None
        row["disposition"] = "resident"
        if row["declaration"]["scope"] == "bot":
            source = row["installed"][0] if row["installed"] else row["generated"]
            env = (_darwin_source(_content(source))["environment"] if manager == "Darwin"
                   else _environment(props.get("Environment", "")))
            if manager == "Linux" and (not row["installed"] or parked is not None):
                env = {}
                for line in _content(source).decode().splitlines():
                    if line.startswith("Environment="):
                        for entry in shlex.split(line.partition("=")[2]):
                            name, separator, value = entry.partition("=")
                            if not separator or name in env:
                                raise UpdateError("ambiguous uninstalled bot environment")
                            env[name] = value
            tmpdir = env.get("TMUX_TMPDIR")
            if not tmpdir or not Path(tmpdir).is_absolute():
                raise UpdateError("bot definition lacks explicit private tmux directory")
            binding = [row["declaration"]["working_directory"], Path(row["declaration"]["source"]).stem, tmpdir]
            row["bot_binding"] = binding
            if row["installed"]:
                if parked is not None:
                    from .native_session import observe
                    observed = observe(adapter, Path(binding[0]), binding[1], binding[2])
                    row["disposition"] = "running"
                else:
                    observed = _session_state(adapter, row, _file(row))
                    row["disposition"] = {"ready": "running", "absent": "stopped", "dead": "stopped"}.get(observed, "unknown")
                if manager == "Darwin" and not row["scheduled"]:
                    row["defer_native_load"] = (observed != "ready"
                        and props.get("LoadState") == "loaded"
                        and bool(plist.get("RunAtLoad") or plist.get("KeepAlive")))
            else:
                socket = Path(tmpdir) / f"tmux-{os.getuid()}" / binding[1]
                # A correct tmux stop can leave an owned non-listening socket.
                # Inventory has already proved native absence. Reuse the exact
                # endpoint proof without treating generated bytes as installed.
                assert_private_endpoint_quiet(socket, target=row["target"])
                row["disposition"] = "stopped" if masked else "uninstalled"
        if len(row["installed"]) > 1:
            raise UpdateError("consumer has multiple installed definitions")
        if (_host_service(row) and row["saved_native"] is not None
                and row["saved_native"].split()[1:] == ["loaded", "activating"]):
            # Between two restarts, or on its way up: it is meant to run, so the restore starts it.
            for name in ("saved_native", "restore_native"):
                row[name] = row[name].removesuffix("activating") + "active"
    if refused := [row for row in rows if _cannot_pause(row)]:
        if manager == "Darwin" and not _second_look:
            # launchd waits this long before it starts a job again, also one that ended normally. A job that waits
            # longer than a minute is refused.
            import plistlib
            time.sleep(min(60, max(plistlib.loads(_content(row["installed"][0])).get("ThrottleInterval", 10)
                                   for row in refused)))
            return freeze_service_intent(current_snapshot, adapter, install_directory, rendered=rendered,
                                         candidate_snapshot=candidate_snapshot, baseline=baseline, _second_look=True,
                                         leaves=leaves)
        raise _pause_refusal(refused, converts=baseline is not None)
    if candidate_snapshot is not None:
        validate_candidate_consumers(current_snapshot, candidate_snapshot, manager, baseline=baseline, leaves=leaves)
        if rendered is None:
            raise UpdateError("candidate native additions require exact staged bytes")
        old_sources = {row["declaration"]["source"] for row in rows}
        staged = staged_git_declarations(candidate_snapshot, rendered, manager)
        paired = {item["service"] for _, item, _ in staged if item["service"]}
        new = [entry for entry in staged if str(entry[0].source) not in old_sources]
        # One look for all of them. Each is then frozen in its turn and refuses as it did when it was asked for alone.
        look = _new_look([install_directory / declaration.source.name for declaration, _, _ in new], manager, adapter)
        for declaration, item, content in new:
            # The sweep or a briefing slot that a team already here turned on.
            turned_on = (item["enroll"] and item["scope"] == "fleet" and own_setting(declaration.source)
                         and item["fleet"] in (current_snapshot or {}).get("fleets", {}))
            if turned_on:
                _assert_no_earlier_link(install_directory / declaration.source.name)
            rows.append({**_freeze_added(candidate_snapshot, look, install_directory, declaration, item, content, paired),
                         **({"switch": "on"} if turned_on else {})})
        if current_snapshot is not None:
            _follow_switches(rows, current_snapshot, candidate_snapshot, adapter, install_directory,
                             {str(entry[0].source): entry for entry in staged}, paired, manager)
        if baseline is not None:
            originals = {row["declaration"]["source"]: row for row in rows if row["bot_binding"]}
            for declaration, item, content in staged:
                old = originals.get(str(declaration.source))
                if old is not None:
                    env = _darwin_source(content)["environment"] if manager == "Darwin" else {
                        key: value for line in content.decode().splitlines() if line.startswith("Environment=")
                        for entry in shlex.split(line.partition("=")[2])
                        for key, _, value in (entry.partition("="),)}
                    if env.get("TMUX_TMPDIR") != old["bot_binding"][2]:
                        raise UpdateError("sealed conversion cannot change the private native session socket")
        phases = {item["source"]: item["phase"] for snapshot in (current_snapshot, candidate_snapshot) if snapshot
                  for item in snapshot.get("units", ())}
        for row in rows:
            row["phase"] = phases[row["declaration"]["source"]]
    return rows


def _file(row):
    return row["installed"][0]["path"]


def _session_state(adapter, row, installed=None):
    try:
        if installed is None:
            return adapter.session_state(*row["bot_binding"])
        return adapter.session_state(*row["bot_binding"], installed, row["target"])
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeEvidenceError("session_state", row["target"], "private session unverified") from exc


def _native(adapter, row, function, *args, timeout=30):
    return _call(adapter, function, row["target"], *args, timeout=timeout)


def _activate(adapter, row, file, *, saved=None, starts=False, ask=False, timeout=30):
    """The caller journals pending before requesting a start and owns readiness."""
    target = row["target"]
    note = _start_cause(row, starts, ask)
    if saved is None:
        _activation_effect("svc_activation_start", target, adapter.activation_start, file, target, *note, timeout=timeout)
    else:
        _activation_effect("svc_activation_resume", target, adapter.activation_resume, file, target, saved,
                           *note, timeout=timeout)


def _activation_effect(operation, target, action, *args, timeout):
    try:
        result = action(*args, timeout=timeout)
    except InventoryError as exc:
        raise RuntimeEvidenceError(operation, target, "native refusal (3)") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeEvidenceError(operation, target, "native observation failed or timed out") from exc
    if result.returncode:
        raise RuntimeEvidenceError(operation, target, f"native refusal ({result.returncode})")


def _reload_manager(adapter, target):
    try:
        result = adapter.reload_manager()
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeEvidenceError("svc_activation_reload", target, "native observation failed or timed out") from exc
    if not result.attempted or result.returncode:
        raise RuntimeEvidenceError("svc_activation_reload", target, f"native refusal ({result.returncode})")


def _activation_snapshot(adapter, file, target):
    try:
        return str(adapter.activation_snapshot(file, target))
    except (InventoryError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeEvidenceError("svc_activation_snapshot", target, "native snapshot unverified") from exc


def _prepare_bot_readiness(store, record, progress, row, adapter, root):
    """Retain the lifecycle's readiness fence before this bot's native start."""
    if progress.get("readiness") is None:
        fence = _native(adapter, row, "svc_activation_bot_fence", root, row["bot_binding"][0]).split("\t")
        if len(fence) != 2 or not fence[0].isdigit() or int(fence[0]) <= 0 or not fence[1]:
            raise UpdateError("bot readiness fence is incomplete")
        progress["readiness"] = {"ceiling": int(fence[0]), "token": fence[1]}
        store.save(record)


def _start_cause(row, starts, ask=False):
    """The bot directory and the start's cause, update, for a native verb whose
    call *starts* a bot's unit. The verb notes the cause for the unit's
    start-bot.sh just before that call and drops it if the call fails. Nothing
    for a call that starts no bot. With `ask`, the verb doesn't wait for the start."""
    return (row["bot_binding"][0], "update", *((True,) if ask else ())) if row["bot_binding"] and starts else ()


class NoTelegramToken(UpdateError):
    """The bot answered that it is up without the bridge its configuration asks for."""


class WaitsAtFirstUse(UpdateError):
    """The bot's window waits at one of Claude's first-use screens, which it does not get past by itself (first_use.py)."""

    def __init__(self, seen, failed=None):
        self.seen = seen
        super().__init__(f"bot {seen}; " + (f"starting it again failed: {failed}" if failed
                                            else "its original start remains pending"))


def service_is_back(adapter, progress):
    """Does the service manager have this unit again, unmasked and loaded, though its restore failed (#2737)?

    From then on the system starts a bot by itself, whatever became of the update's own start. None when that cannot
    be told, as of a unit that systemd itself cannot load (`bad-setting`, `error`). Then nothing is claimed, and such a
    bot stays watched: an alert too many, never one too few. It is asked while another error is being saved, so
    nothing that goes wrong here may end the restore.
    """
    row = progress["intent"]
    if progress.get("restore") != "pending":  # never asked of the service manager
        return False
    added = row.get("kind") == "added"
    try:
        observed = observe_unit_state(adapter, row["destination"] if added else _file(row), row["target"])
        return observed.load == ("loaded" if added else row["restore_native"].split()[1])
    except Exception:
        return None


def added_is_down(adapter, row):
    """Whether the service manager has a unit that a first start added as anything but running; False when it can't tell."""
    try:
        return observe_unit_state(adapter, row["destination"], row["target"]).active != "active"
    except (OSError, ValueError, RuntimeError):
        return False


def _start_past_first_use(store, record, progress, row, adapter, root, source, installed):
    """Start a bot again that the last try found at one of Claude's first-use screens, if it still waits there. Its
    process never learns that a person has been past them since, and no work of its own is lost with it. The start gets
    a fence of its own: behind the first one stand the lines of the start that it replaces. When it fails, the bot still
    counts as waiting there, so the next try starts it again."""
    if progress.get("first_use") and (seen := first_use.waiting(adapter, row["bot_binding"][0])):
        progress["readiness"] = None
        try:
            _prepare_bot_readiness(store, record, progress, row, adapter, root)
            _activation_effect("svc_bot_enroll_exact", row["target"], adapter.bot_enroll,
                               source, installed, row["target"], *_start_cause(row, True),
                               timeout=unit_start_budget(source, source.read_bytes()))
        except (OSError, ValueError, RuntimeError) as exc:
            raise WaitsAtFirstUse(seen, exc) from exc


def boot_delay(unit, content):
    """How many seconds this bot's unit waits before it starts, so that not all start at the same moment."""
    return unit_start_budget(Path(unit), content) - 30


def asks_first(progress):
    """Is this a bot that the restore still has to start, on a computer where a start can be asked for without waiting?"""
    row = progress["intent"]
    return (row["manager"] == "Linux" and bool(row["bot_binding"]) and row["disposition"] == "running"
            and not row.get("preserved_mask") and not progress.get("stop_asked")
            and progress.get("restore") in (None, "files"))


def ask_again(store, key, adapter):
    """An earlier run asked for this bot's start and was cut off before it looked at it. When the bot neither runs nor
    starts by now, that start is lost, as after a restart of the computer when nothing else starts its unit. The bot
    then gets a start of its own again, with a fence from right before it."""
    progress = store.load()["consumers"][key]
    if (progress.get("restore") != "pending" or "restore_error" in progress
            or not asks_first({**progress, "restore": "files"})):
        return
    try:
        record, progress, row = _row(store, key)
        file = row["destination"] if row.get("kind") == "added" else _file(row)
        observed = observe_unit_state(adapter, file, row["target"])
    except (OSError, ValueError, RuntimeError):
        return  # its turn says what is wrong with it
    if observed.load == "loaded" and observed.active == "inactive":
        progress.update(restore="files", readiness=None)
        store.save(record)


def _wait_bot_readiness(progress, row, adapter, root, installed):
    """Observe the original fenced start using the shared lifecycle's full budget. What the unit waits before its start
    comes on top: a start that was only asked for may still have all of it ahead."""
    fence = progress.get("readiness")
    if (not isinstance(fence, dict) or set(fence) != {"ceiling", "token"}
            or type(fence["ceiling"]) is not int or fence["ceiling"] <= 0
            or not isinstance(fence["token"], str) or not fence["token"]):
        raise UpdateError("original bot readiness fence is unavailable; start remains pending")
    limit = fence["ceiling"] + boot_delay(installed, Path(installed).read_bytes())
    readiness = _native(adapter, row, "svc_activation_bot_ready", root, row["bot_binding"][0],
                        str(limit), fence["token"], row["bot_binding"][2], timeout=limit + 30)
    if readiness == "no-token":
        raise NoTelegramToken("bot has no Telegram bot token; its original start remains pending")
    if seen := first_use.answered(readiness):
        raise WaitsAtFirstUse(seen)
    if readiness not in {"bridge-ready", "session-ready"}:
        raise UpdateError("bot readiness outcome is unknown; original start remains pending")
    return _session_state(adapter, row, installed) == "ready"


def _row(store, key):
    store._assert_locked()
    record = store.load()
    return record, *_frozen(record, key)


def _frozen(record, key):
    row = record["consumers"][key]
    intent = row["intent"]
    if intent["target"] != key or record["scope"].get(key) != _hash(intent):
        raise UpdateError("consumer differs from frozen scope")
    return row, intent


#: On a unit's progress from right before it is stopped or started together with others until that is seen done. Of a
#: joint call that was cut off or failed nobody can say which units it reached. So the unit is asked for once more,
#: by itself, which changes nothing for one that it did reach. Taken off with that second time.
_ASKED_TOGETHER = "asked_together"


def _look_each(adapter, asks):
    """Keep only verified answers. An incomplete read leaves every unit to its own turn."""
    try:
        answers = adapter.observe_units(asks)
    except (OSError, InventoryError, subprocess.SubprocessError):
        return {}
    if len(answers) != len(asks):
        return {}
    return {ask: answer for ask, answer in zip(asks, answers) if answer is not None}


class _OneLook:
    """One pass over units: frozen ones, or new ones while they are frozen. Consume each native witness once, falling
    back to an individual read."""

    def __init__(self, adapter, asks):
        self._adapter, self._list, self.seen = adapter, None, _look_each(adapter, asks)

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    def catalog(self, *names):
        if names:
            return self._adapter.catalog(*names)
        if self._list is None:
            self._list = self._adapter.catalog()
        return self._list

    def unit_state(self, file, target):
        state = self.seen.pop(("state", str(file), target), None)
        return state if state is not None else self._adapter.unit_state(file, target)

    def observe_quiet(self, file, target, known_group, settle_s):
        if not known_group and not settle_s:
            quiet = self.seen.pop(("quiet", str(file), target), None)
            if quiet is not None:
                return quiet
        return self._adapter.observe_quiet(file, target, known_group, settle_s)


def _in_one_go(row):
    """Whether the calls for many units take this one: a timer, or a service that one starts, with a file of its own.
    One whose published file was missing has its own turn: a joint call is only for units that are as they were frozen."""
    if row.get("kind") == "added":
        return row["manager"] == "Linux" and row["scheduled"] and row["enroll"] and row["enabled"]
    return (row["manager"] == "Linux" and (row["scheduled"] or row["target"].endswith(".timer")) and not row["bot_binding"]
            and not is_unit_template(row["target"]) and not row.get("legacy_parked") and not row.get("puts_back")
            and bool(row["installed"])
            and row["restore_native"].split()[1] == "loaded")


def quiet_look(rows, adapter):
    """``adapter`` for one look at whether these stopped units, and the new ones, are quiet (``observe_quiet``)."""
    asks = [("state", row["destination"], row["target"]) if row.get("kind") == "added"
            else ("quiet", _file(row), row["target"])
            for row in rows if row.get("manager") == "Linux" and not is_unit_template(row["target"])
            and (row.get("kind") == "added" or row["installed"] and not row.get("preserved_mask"))]
    return _OneLook(adapter, asks) if len(asks) > 1 else adapter


def _new_look(files, manager, adapter):
    """``quiet_look`` for new units that have no row yet, each by the file it is going to have. The preparation freezes
    them after this one look (``_freeze_added``), and every later step looks at their rows in the same way."""
    return quiet_look([{"kind": "added", "manager": manager, "target": file.name, "destination": str(file)}
                       for file in files], adapter)


def _darwin(adapter, row):
    if row["manager"] == "Darwin":
        validate_darwin_unit(adapter, row["target"], source=_content(row["generated"]),
            installed_path=_file(row), working_directory=row["declaration"]["working_directory"],
            environment=dict(row["declaration"]["environment"]), original=dict(row["properties"]))


def _park_path(store, row):
    # ``session_gone`` says how a stop went, not what the bot is. Left in, it would name another place, where the
    # restore does not look, and the bot would not come back.
    return store.work / "native" / _hash({name: value for name, value in row.items() if name != "session_gone"})


def retire_native_parking(store, record):
    """Retire only the verified before-images of a finished request."""
    store._assert_locked()
    stage_error = record.get("stage_error")
    if isinstance(stage_error, dict) and stage_error.get("stage") == "retire-render":
        # A retirement interruption did not undo the completed native restore.
        record = {**record, "stage_error": None}
    if not healthy_done(record):
        return
    directory = store.work / "native"
    if (directory.resolve() != directory or not directory.is_dir()
            or directory.stat().st_uid != os.getuid()):
        return
    for target, progress in record.get("consumers", {}).items():
        if (progress.get("park") != "done" or progress.get("restore") != "done"
                or not (progress.get("publication_complete") or progress["intent"].get("switch") == "off")):
            continue
        row = progress["intent"]
        if row.get("parking_request") != record["request_id"] or row["target"] != target:
            continue
        digest = _hash(row)
        if record["scope"].get(target) != digest:
            continue
        saved = row["installed"][0]
        parked = directory / digest
        if saved["link"] is not None:
            # Restore returned the symlink to its native directory, unless the job was turned off.
            if row.get("switch") == "off" and parked.is_symlink() and os.readlink(parked) == saved["link"]:
                parked.unlink()
                _sync(directory)
            continue
        try:
            info = parked.lstat()
        except FileNotFoundError:
            continue
        expected = _content(saved)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != saved["mode"] or info.st_size != len(expected)):
            continue
        with parked.open("rb") as stream:
            if stream.read(len(expected) + 1) != expected:
                continue
        parked.unlink()
        _sync(directory)


def _park(store, record, progress, row):
    parked = _parking_place(store, row)
    if progress.get("park") is None:
        _check(row["installed"][0])
        progress["park"] = "pending"
        store.save(record)
    _move_to_parking(row, parked)
    progress["park"] = "done"
    store.save(record)


def _parking_place(store, row):
    parked = _park_path(store, row)
    parked.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parked.parent.is_symlink() or parked.parent.resolve() != parked.parent:
        raise UpdateError("native parking directory is redirected")
    return parked


def _move_to_parking(row, parked):
    source = Path(_file(row))
    if source.exists() or source.is_symlink():
        _check(row["installed"][0])
        if parked.exists() or parked.is_symlink():
            raise UpdateError("both native definition and parked node exist")
        os.replace(source, parked)
        _sync(source.parent)
        _sync(parked.parent)
    elif not (parked.exists() or parked.is_symlink()):
        raise UpdateError("native definition and parked node are both absent")
    # Symlink before images retain their literal link, including relative links.
    saved = row["installed"][0]
    if saved["link"] is not None:
        if not parked.is_symlink() or os.readlink(parked) != saved["link"]:
            raise UpdateError("parked native link changed")
    elif parked.is_symlink() or parked.read_bytes() != _content(saved) or parked.stat().st_mode & 0o777 != saved["mode"]:
        raise UpdateError("parked native definition changed")


def _retain_legacy_parking(store, record, progress, row):
    """Transfer a proved before-image into this update's existing parking slot."""
    saved = row["installed"][0]
    source, parked = Path(saved["path"]), _park_path(store, row)
    if os.path.lexists(source):
        raise UpdateError("original parked native path reappeared")
    blob = Path(row["legacy_parked"]["journal"]).parent / "blobs" / saved["sha256"]
    if (blob.is_symlink() or blob.resolve() != blob or not blob.is_file()
            or blob.stat().st_uid != os.getuid() or hashlib.sha256(blob.read_bytes()).hexdigest() != saved["sha256"]):
        raise UpdateError("original parked native before-image changed")
    if progress.get("park") is None:
        progress["park"] = "pending"
        store.save(record)
    parked.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parked.parent.resolve() != parked.parent:
        raise UpdateError("native parking directory is redirected")
    if not os.path.lexists(parked):
        fd, name = tempfile.mkstemp(prefix=".retained-", dir=parked.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), saved["mode"])
                stream.write(_content(saved))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, parked)
            _sync(parked.parent)
        finally:
            temporary.unlink(missing_ok=True)
    _park(store, record, progress, row)


def _preserved_mask_quiet(row, adapter):
    retained = row["preserved_mask"]
    if os.path.lexists(retained["installed_path"]):
        raise UpdateError("installed definition would shadow the preserved runtime mask")
    _check(retained["snapshot"])
    observed = observe_unit_state(adapter, retained["installed_path"], row["target"])
    if observed[:2] != ("masked-runtime", "masked") or observed.active not in {"inactive", "failed"}:
        raise UpdateError("preserved runtime mask is no longer the effective quiet native state")
    binding = row["bot_binding"]
    socket = Path(binding[2]) / f"tmux-{os.getuid()}" / binding[1] if binding else None
    return assert_quiescent(adapter, installed_file=Path(row["declaration"]["source"]),
                            target=row["target"], socket_path=socket).details


_PAUSED = "paused, runtime mask preserved; installed publication withheld"


def _bot_runs(adapter, row, installed, key):
    """Does this bot run with a ready session, and what was read."""
    state = observe_unit_state(adapter, installed, key)
    # launchd's job ends once it has launched the session, which lives on.
    if (state.load, state.active) != ("loaded", "active") and not (
            row["manager"] == "Darwin" and state == ("unchanged", "loaded", "inactive")):
        return False, str(state)
    session = _session_state(adapter, row, installed)
    return session == "ready", f"{state}, session {session}"


def _paused_bot_decided(store, key, adapter):
    """A bot this update left paused is a health error until someone decides (#2699).

    The update starts nothing and publishes nothing over the mask: nothing proves
    who placed it, or that the bot's session would resume. So the error keeps the
    update pending, and every restore pass (`host update continue` included)
    reads again whether a stop is recorded for the bot (`bot stop`) or it runs
    again. Either one ends it.
    """
    from .stop_record import read_stop
    record, progress, row = _row(store, key)
    fleet, bot = row["declaration"].get("fleet"), row["declaration"].get("bot")
    if read_stop(Path(row["bot_binding"][0])) is not None:
        decided = "the bot's stop is recorded"
    else:
        installed = row["preserved_mask"]["installed_path"]
        running = False
        try:
            running, state = _bot_runs(adapter, row, installed, key)
        except RuntimeEvidenceError as exc:
            state = f"unreadable, {exc}"
        if not running:
            choice = (f"either resume it (claudlobby --fleet {fleet} bot start {bot}) or record that it "
                      f"stays stopped (claudlobby --fleet {fleet} bot stop {bot} --now), and run "
                      "claudlobby host update continue")
            if state.split()[:2] == ["masked-runtime", "masked"]:
                raise UpdateError(f"this update left bot {fleet}/{bot} paused: {key} keeps its runtime mask "
                                  "and no stop is recorded for the bot, so its unit file was not published. "
                                  f"Clear the mask (systemctl --user unmask --runtime {key}), then {choice}")
            raise UpdateError(f"this update left bot {fleet}/{bot} down: {key} does not read as running "
                              f"(native state: {state}) and no stop is recorded for the bot: {choice}")
        decided = "the bot runs again"
    outcome = f"{_PAUSED}; {decided}"
    if progress.get("outcome") != outcome:
        progress["outcome"] = outcome
        store.save(record)
    return progress


def observe_quiet(store, key, adapter):
    """Fresh final observation; caller holds its exclusive maintenance fence."""
    record, _progress, _intent = _row(store, key)
    evidence = _note_quiet(record, key, adapter)
    store.save(record)
    return evidence


def _note_quiet(record, key, adapter):
    _progress, row = _frozen(record, key)
    if row.get("kind") == "added":
        evidence = observe_added_absence(row, adapter)
    elif row.get("preserved_mask"):
        evidence = _preserved_mask_quiet(row, adapter)
    elif not row["installed"] or is_unit_template(key):
        evidence = {"uninstalled_or_template": True, "intent": _hash(row)}
    else:
        binding = row["bot_binding"]
        socket = (Path(binding[2]) / f"tmux-{os.getuid()}" / binding[1]) if binding else None
        evidence = assert_quiescent(adapter, installed_file=Path(_file(row)), target=key,
                                    socket_path=socket).details
    record["quiet"][key] = {"identity": record["scope"][key], "evidence_sha256": _hash(evidence)}
    return evidence


def native_state_matches(row, observed, *, stopping=False):
    """Enrollment and load stay fixed. Scheduled work may finish between observations. At the stop, a timer or
    non-bot service that has gone down to inactive is also as the stop needs it, and so is a failed timer, which
    the pause resets; the restore brings each back as frozen. So is one of the computer's own services that keeps
    stopping: it reads activating between two starts, ends failed once it is masked, and the pause resets it. No
    other failed or activating service is: the pause does not reset it.

    A bot whose session is proven gone (``session_gone``) passes whatever its unit is doing. After a restart of the
    computer the fence turns its launcher away again and again, so the unit alternates between states; the stop that
    follows takes the unit away and so ends these tries."""
    before, after = row["saved_native"].split(), observed.split()
    if row["scheduled"]:
        return before[:2] == after[:2] and len(after) == 3 and after[2] in {"active", "activating", "inactive", "failed"}
    if observed == row["saved_native"]:
        return True
    if row["bot_binding"]:
        return bool(stopping and row.get("session_gone") and before[:2] == after[:2] and len(after) == 3)
    down = ({"inactive", "failed", "activating"} if _host_service(row) else
            {"inactive", "failed"} if row["target"].endswith(".timer") else {"inactive"})
    return (stopping and before[:2] == after[:2] and len(after) == 3
            and before[2] == "active" and after[2] in down)


_NO_BOT_START = "A bot cannot start while the update's fence is up, so no command clears this"


def _drift_remedy(row, key, observed):
    """What clears a drift. A command is named only where it is known to run no launcher, so it works under the fence."""
    saved, now = row["saved_native"].split(), observed.split()
    gone = row.get("session_gone")  # such a bot need not run again for its stop to pass (``native_state_matches``)
    step = f'Put {key} back to "{" ".join(saved[:2]) if gone else row["saved_native"]}"'
    if row["bot_binding"] and not gone and saved[2] == "active" and (len(now) != 3 or now[2] != "active"):
        return _NO_BOT_START
    if len(now) == 3 and row["manager"] == "Linux":
        if now[1] == "masked" and saved[1] != "masked":
            step = f"Run systemctl --user unmask {'--runtime ' if now[0] == 'masked-runtime' else ''}{key}"
        elif now[1] == saved[1]:
            if {now[0], saved[0]} == {"enabled", "disabled"}:
                step = f"Run systemctl --user {saved[0].removesuffix('d')} {key}"
            elif saved[0] == "disabled" and now[0] == "enabled-runtime":
                step = f"Run systemctl --user disable --runtime {key}"
            elif now[2] == "failed":
                step = f"Run systemctl --user reset-failed {key}"
            elif now[2] == "activating" or (saved[2] == "inactive" and now[2] == "active"):
                step = f"Run systemctl --user stop {key}"
    return f"{step}, then run claudlobby host update continue"


def _drifted(subject, key, saved, observed, remedy):
    return UpdateError(f'{subject} drifted before stop: {key} was "{saved}" when this update was prepared '
                       f'and reads "{observed}" now. {remedy}')


def session_gone(row, key, adapter):
    """Whether a bot's session is gone. The proof is the one the quiet check takes after a stop: the bot's private
    socket missing, or owned and refusing a connection, so no tmux server is listening. The session observer, which
    also checks the bot's binding, must not read it ready. A socket that still accepts, or a read that fails, is no
    proof."""
    binding = row["bot_binding"]
    if _session_state(adapter, row) == "ready":
        return False
    try:
        assert_private_endpoint_quiet(Path(binding[2]) / f"tmux-{os.getuid()}" / binding[1], target=key)
    except RuntimeEvidenceError:
        return False
    return True


def bots_that_went_down(record, adapter):
    """The bots this update froze running whose session is gone, and that nobody stopped. Nothing but the update's
    own restore starts them again as they were."""
    from .stop_record import read_stop
    return sorted(row["declaration"]["bot"] for key, row in
                  ((key, item["intent"]) for key, item in record["consumers"].items())
                  if row["bot_binding"] and row.get("kind") != "added" and row["disposition"] == "running"
                  and read_stop(Path(row["bot_binding"][0])) is None and session_gone(row, key, adapter))


def past_finishing(record, adapter):
    """Whether this update no longer finishes by itself: the unit of a bot that it froze running, and that nobody
    stopped, is not as it was, as after a restart of the computer. A person could still end it with `continue`, but
    until then no bot starts. Closed, it lets them start at once, and nobody has to be there. Every such bot is asked
    for, so that one that can't be read is never passed over."""
    from .stop_record import read_stop
    return not all([native_state_matches(row, _activation_snapshot(adapter, _file(row), key))
                    for key, row in ((key, item["intent"]) for key, item in record["consumers"].items())
                    if row["bot_binding"] and row.get("kind") != "added" and row["disposition"] == "running"
                    and read_stop(Path(row["bot_binding"][0])) is None])


def mark_session_gone(store, key, adapter):
    """Mark a bot this update froze running whose session is gone (``session_gone``). Nothing can start it again
    while the fence is up, so its stop needs no checkpoint and the restore starts it as frozen. Without the proof
    the bot keeps its checkpoint and every refusal."""
    record, progress, row = _row(store, key)
    if not progress.get("session_gone"):
        if not session_gone(row, key, adapter):
            return False
        progress["session_gone"] = True
        store.save(record)
    return True


def _stop_carried_out(adapter, row, key):
    """Has a stop taken this bot's unit away? The stop's record alone proves nothing, as a stop writes
    it first, and a unit this update parked still has its mask."""
    from .stop_record import read_stop
    installed = Path(_file(row))
    return (read_stop(Path(row["bot_binding"][0])) is not None and not os.path.lexists(installed)
            and observe_unit_state(adapter, installed, key)
            in {("not-found", "not-found", "inactive"), ("unchanged", "unloaded", "inactive")})


def check_delivery_recipient(progress, adapter):
    """A completed restore can subsequently lose its session or be deliberately stopped."""
    row = progress["intent"]
    if _stop_carried_out(adapter, row, row["target"]):
        progress["stop_asked"] = True
    elif _session_state(adapter, row, Path(_file(row))) != "ready":
        raise UpdateError("bot session is not ready for held delivery")


def _end_note(bot_dir):
    """End a note to leave this bot alone (`bot leave-alone`). The session that it protected is gone, and the restore
    starts the bot. When that start fails before the bot has a new session, keepalive brings it back, which it would
    not do while the note stands."""
    from . import leave_alone
    try:
        leave_alone.end(bot_dir, by="update")
    except leave_alone.LeaveAloneError:
        pass  # it can't be removed, and then it ends with the bot's new session


def quiesce_together(store, keys, adapter):
    """Stop these timers, or the services that they start, in one go on Linux, and answer with those that keep their own
    turn (``quiesce_consumer``): all of them when one is not as it was frozen, and otherwise each that is not seen down."""
    store._assert_locked()
    record = store.load()
    consumers = record["consumers"]
    new = [key for key in keys if consumers[key]["intent"].get("kind") == "added"]
    look = quiet_look([consumers[key]["intent"] for key in new], adapter)
    # A new unit has nothing to stop. Under the same lock, check each frozen
    # placement and save the read-only results together, before any stops.
    # On refusal keep exactly the units already proved absent.
    checked = False
    try:
        for key in new:
            progress, row = _frozen(record, key)
            observe_added_absence(row, look)
            progress["stop"] = "done"
            checked = True
    finally:
        if checked:
            store.save(record)
    plain = [key for key in keys if key not in new and _in_one_go(consumers[key]["intent"])
             and consumers[key].get("stop") is None and consumers[key].get("park") is None]
    if len(plain) > 1:
        _pause_together(store, plain, adapter)
    consumers = store.load()["consumers"]
    return [key for key in keys if consumers[key].get("stop") != "done"]


def _pause_together(store, keys, adapter):
    record = store.load()
    units = [(key, *_frozen(record, key)) for key in keys]
    pairs = [(_file(row), key) for key, _, row in units]
    caller = str(os.getpid())
    places = [_parking_place(store, row) for _, _, row in units]
    for _key, _progress, row in units:
        _check_generated(row)
        _check(row["installed"][0])
    try:
        callers = adapter.caller_statuses(caller, pairs)
    except (OSError, InventoryError, subprocess.SubprocessError):
        return
    if len(callers) != len(pairs) or any(status != Caller.EXTERNAL for status in callers):
        return
    asks = [("snapshot", file, key) for file, key in pairs]
    seen = _look_each(adapter, asks)
    if not all(ask in seen and native_state_matches(row, str(seen[ask]), stopping=True)
               for ask, (_, _, row) in zip(asks, units)):
        return
    for _, progress, _ in units:
        # The stop has begun (``stops_begun``) before the first file moves. A run after a cut-off would otherwise compare
        # what is installed with what was reviewed, and refuse for the files that this one moved.
        progress.update({"park": "pending", "stop": "pending", _ASKED_TOGETHER: True})
    store.save(record)
    for (_, _, row), parked in zip(units, places):
        _move_to_parking(row, parked)
    for key, progress, _ in units:
        progress["park"] = "done"
        record_coverage(record, "pausing", key)
    store.save(record)
    try:
        paused = adapter.activation_pause_each(caller, pairs, timeout=120)
    except (OSError, InventoryError, subprocess.SubprocessError):
        return
    if len(paused) != len(units):
        return
    look = quiet_look([row for _, _, row in units], adapter)
    for (key, progress, row), stopped in zip(units, paused):
        if stopped and ("quiet", _file(row), key) in look.seen:
            _note_quiet(record, key, look)
            del progress[_ASKED_TOGETHER]
            progress["stop"] = "done"
            record_coverage(record, "quiet", key)
    store.save(record)


def quiesce_consumer(store, key, adapter):
    record, progress, row = _row(store, key)
    if row.get("kind") == "added":
        observe_added_absence(row, adapter)
        progress["stop"] = "done"
        store.save(record)
        return progress
    if row.get("preserved_mask"):
        observe_quiet(store, key, adapter)
        record, progress, row = _row(store, key)
        progress["stop"] = "done"
        store.save(record)
        return progress
    if not row["installed"]:
        progress["stop"] = "done"
        store.save(record)
        return progress
    if (row["bot_binding"] and progress.get("stop") is None and not row.get("legacy_parked")
            and not os.path.lexists(_park_path(store, row))
            and _stop_carried_out(adapter, row, key)):
        # Stopped after this update noted its unit: it is quiet, and the restore leaves it down.
        observe_quiet(store, key, adapter)
        record, progress, row = _row(store, key)
        progress.update(stop="done", stop_asked=True, session_gone=True)
        store.save(record)
        return progress
    if progress.get("session_gone"):
        row = {**row, "session_gone": True}
    _check_generated(row)
    _darwin(adapter, row)
    if not is_unit_template(key) and progress.get("stop") is None and (progress.get("park") is None or row.get("legacy_parked")):
        if not row.get("legacy_parked"):
            _check(row["installed"][0])
        try:
            caller = adapter.caller_status(_file(row), key, str(os.getpid()))
        except (InventoryError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeEvidenceError("svc_activation_assert_external", key, "native observation failed or timed out") from exc
        if caller != 0:
            raise RuntimeEvidenceError("svc_activation_assert_external", key, f"native refusal ({caller})")
        observed = (str(observe_unit_state(adapter, _file(row), key)) if row.get("legacy_parked")
                    else _activation_snapshot(adapter, _file(row), key))
        if not native_state_matches(row, observed, stopping=True):
            raise _drifted("native state", key, row["saved_native"], observed, _drift_remedy(row, key, observed))
        if row["bot_binding"] and not row.get("legacy_parked") and not progress.get("session_gone"):
            session = _session_state(adapter, row, _file(row))
            if session not in {"ready", "absent", "dead"}:
                raise UpdateError("bot session disposition is unknown before stop")
            disposition = "running" if session == "ready" else "stopped"
            if disposition != row["disposition"]:
                remedy = (_NO_BOT_START if row["disposition"] == "running"
                          else "Stop its session without stopping its unit, then run claudlobby host update continue")
                raise _drifted("bot session disposition", key, row["disposition"], disposition, remedy)
    if row["manager"] == "Linux":
        if row.get("legacy_parked"):
            _retain_legacy_parking(store, record, progress, row)
        else:
            _park(store, record, progress, row)
    if is_unit_template(key):
        progress["stop"] = "done"
        store.save(record)
        return progress
    if (row.get("legacy_parked", {}).get("paused_native")
            and row["saved_native"].split()[:2] == ["masked-runtime", "masked"]):
        # The old completed producer pause is not repeated. Its before-image is
        # now in this operation's parking slot; freshly prove current quiet.
        observe_quiet(store, key, adapter)
        record, progress, row = _row(store, key)
        progress["stop"] = "done"
        store.save(record)
        return progress
    if progress.get("stop") is None or progress.pop(_ASKED_TOGETHER, None):
        proof = progress.get("checkpoint")
        if (row["bot_binding"] and proof is not None and not progress.get("session_gone")
                and proof.get("kind") == "native-session-v1"):
            from .native_session import verify_live
            verify_live(Path(row["bot_binding"][0]), proof, adapter)
        progress["stop"] = "pending"
        record_coverage(record, "pausing", key)
        store.save(record)
        capability = ()
        if row["bot_binding"]:
            capability = ("bot-owned", *row["bot_binding"])
        elif row["manager"] == "Linux" and (row["scheduled"] or _host_service(row)):
            capability = ("timer-owned",)  # the pause may clear a failure that is left
        _activation_effect("svc_activation_pause", key, adapter.activation_pause, _file(row), key,
                           row["restore_native"], str(os.getpid()), *capability, timeout=120)
    observe_quiet(store, key, adapter)
    # observe_quiet reloads the same record; preserve its fresh receipt.
    record, progress, row = _row(store, key)
    if row["bot_binding"] and row["disposition"] == "running":
        _end_note(Path(row["bot_binding"][0]))
    progress["stop"] = "done"
    record_coverage(record, "quiet", key)
    store.save(record)
    return progress


def unload_again(store, key, adapter):
    """On a Mac, stop once more what launchd has loaded again since its stop. macOS keeps the file of a stopped job in
    its place, so the next start of the computer loads it, and the restore would then keep the old definition. A bot
    whose session answers is left to the quiet check, which refuses it."""
    _record, progress, row = _row(store, key)
    if (not progress.get("stop") or row.get("kind") == "added" or not row["installed"]
            or observe_unit_state(adapter, _file(row), key).load != "loaded"
            or row["bot_binding"] and not session_gone(row, key, adapter)):
        return
    _activation_effect("svc_activation_pause", key, adapter.activation_pause, _file(row), key,
                       row["restore_native"], str(os.getpid()),
                       *(("bot-owned", *row["bot_binding"]) if row["bot_binding"] else ()), timeout=120)


#: The outcome of a bot that was asked to stop, and that somebody started before the restore ended.
STARTED_SINCE = "started again since"


def _assert_after_services(record, row):
    """A schedule starts once this run has tried every service, whether each came back or not (#2737).

    One bot that cannot start would otherwise keep every team's watchdog, checks and alerts off. A run that was cut
    off before a service was tried still starts none. On Linux a timer also waits for the service that it starts.
    """
    run = this_run(record)
    for key, other in record["consumers"].items():
        if other.get("restore") == "done" or key.endswith(".timer") or other["intent"].get("switch") == "off" or (
                other["intent"]["manager"] == "Darwin" and other["intent"]["scheduled"]):
            continue
        if other.get("tried") != run:
            raise UpdateError("restore services before schedules")
        if row["target"].endswith(".timer") and key == row["declaration"].get("service"):
            raise UpdateError(f"the service this timer starts is not back: {key}")


def _start_pending(store, record, progress):
    """From here on the unit may be loaded and starting. What an earlier try read of it no longer stands."""
    progress["restore"] = "pending"
    progress.pop("service_back", None)
    store.save(record)


def _started_since(store, record, progress, row, adapter, installed, observed):
    """Does this bot run again, by `bot start` or after a reboot, though no try came to start it itself (#2737)?

    It is taken as it runs. A readiness mark written now would come after that start, so nothing would ever answer it,
    and every `continue` would report a running bot as not ready.
    """
    if observed.split()[1] != "loaded" or not _bot_runs(adapter, row, installed, row["target"])[0]:
        return False
    # Resume clears the runtime mask hidden by the installed Linux file.
    _activate(adapter, row, installed, saved=observed)
    progress.update(restore="done", outcome=STARTED_SINCE)
    store.save(record)
    return True


def _turn_off(store, record, progress, row, adapter):
    """End a job that the team's file switches off. Its definition goes first, then what enables it, and the pause of
    this update last, so a restart in between finds nothing to start. Each step may already be done.

    `restore` is "files" until nothing on disk can start the job, and "pending" from then on: `failed_words` goes by it.
    """
    paused = row.get("preserved_mask")
    installed = Path(paused["installed_path"] if paused else _file(row))
    if progress.get("restore") != "files":
        progress["restore"] = "files"
        store.save(record)
    if os.path.lexists(installed):
        saved = None if paused else row["installed"][0]
        if (saved is None or installed.is_symlink() != (saved["link"] is not None)
                or (os.readlink(installed) != saved["link"] if saved["link"] is not None
                    else installed.read_bytes() != _content(saved))):
            raise UpdateError("the definition of a job to turn off changed")
        installed.unlink()
        _sync(installed.parent)
    if row["manager"] == "Linux":
        for link in _enabling_links(installed):
            if not link.is_symlink():
                raise UpdateError("what enables a job to turn off is not a link")
            link.unlink()  # wherever it points, it only names this unit
            _sync(link.parent)
    progress["restore"] = "pending"
    store.save(record)
    if row["manager"] == "Darwin" and observe_unit_state(adapter, installed, row["target"]).load == "loaded":
        # A restart since the stop loaded it again.
        _activation_effect("svc_activation_pause", row["target"], adapter.activation_pause, installed,
                           row["target"], row["restore_native"], str(os.getpid()), timeout=120)
    _activation_effect("svc_activation_retire", row["target"], adapter.activation_retire,
                       installed, row["target"], timeout=30)
    progress.update(restore="done", outcome="turned off")
    store.save(record)
    return progress


def _committed(row, declarations):
    """This unit's declaration in the committed configuration, bound as it was."""
    declaration = next((item for item in declarations if str(item.source) == row["declaration"]["source"]), None)
    if (declaration is None or str(declaration.working_directory) != row["declaration"]["working_directory"]
            or getattr(declaration, "bot", row["declaration"].get("bot")) != row["declaration"].get("bot")):
        raise UpdateError("restored consumer binding differs from committed configuration")
    return declaration


def _publication(row, declaration, parked):
    """The bytes to publish, once what is in the unit's place is seen to be this update's own. The committed generated
    source is the only input, and its hash is on the record before the exact frozen installed node is touched."""
    source, old = Path(_file(row)), row["installed"][0]
    candidate = declaration.source.read_bytes()
    if source.exists() or source.is_symlink():
        if source.is_symlink():
            if old["link"] is None or os.readlink(source) != old["link"] or str(source.resolve()) != old["resolved"]:
                raise UpdateError("installed consumer link ownership changed")
            if source.read_bytes() != candidate:
                raise UpdateError("installed consumer link differs from committed definition")
        elif (old["link"] is not None or source.read_bytes() not in (_content(old), candidate)
              or source.stat().st_mode & 0o777 not in {old["mode"], declaration.source.stat().st_mode & 0o777}):
            raise UpdateError("installed consumer ownership changed")
    elif not (row["manager"] == "Linux" and (parked.exists() or parked.is_symlink())):
        raise UpdateError("restored native definition is absent")
    return candidate


def _publish(row, declaration, candidate, parked):
    source, old = Path(_file(row)), row["installed"][0]
    if source.is_symlink():
        return
    # Returning a symlink preserves its literal spelling; generated
    # publication has already updated its committed destination.
    if old["link"] is not None:
        if not parked.is_symlink() or os.readlink(parked) != old["link"]:
            raise UpdateError("parked native link changed")
        os.replace(parked, source)
        if source.read_bytes() != candidate or str(source.resolve()) != old["resolved"]:
            raise UpdateError("restored native link differs from committed definition")
    else:
        if parked.exists() and (parked.is_symlink() or parked.read_bytes() != _content(old)):
            raise UpdateError("parked native definition changed")
        fd, name = tempfile.mkstemp(prefix=".update-native-", dir=source.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(candidate)
                stream.flush()
                os.fchmod(stream.fileno(), declaration.source.stat().st_mode & 0o777)
                os.fsync(stream.fileno())
            os.replace(temporary, source)
        finally:
            temporary.unlink(missing_ok=True)
    _sync(source.parent)


def restore_together(store, keys, adapter, snapshot):
    """Put these timers back, or the services that they start, in one go on Linux, each as ``restore_consumer`` does it.
    A unit that is not seen back keeps its own turn there, which decides and says why. So does every unit left when a step
    for all of them fails, and every one when one of them is not as it was frozen."""
    store._assert_locked()
    record = store.load()
    rows = {key: record["consumers"][key]["intent"] for key in keys if record["consumers"][key].get("restore") is None}
    try:
        chosen = [(key, *_frozen(record, key)) for key, row in rows.items() if row.get("switch") != "off" and _in_one_go(row)]
        if len(chosen) > 1:
            _restore_together(store, record, chosen, adapter, snapshot)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass


@dataclass
class _Back:
    """One unit on its way back with others."""
    key: str
    progress: dict
    row: dict
    content: bytes
    declaration: object = None
    desired: str = ""
    held: dict | None = None

    @property
    def new(self):
        return self.row.get("kind") == "added"

    @property
    def file(self):
        return self.row["destination"] if self.new else _file(self.row)


def _units_back(store, record, chosen, adapter, declarations):
    """Those of these units that nothing speaks against."""
    look = quiet_look([row for _, _, row in chosen if row.get("kind") == "added"], adapter)
    units, services = [], set()
    for key, progress, row in chosen:
        try:
            if key.endswith(".timer"):
                _assert_after_services(record, row)
            if row.get("kind") == "added":
                _declaration, content = _added(row, declarations)
                observe_added_absence(row, look)
                units.append(_Back(key, progress, row, content))
                continue
            declaration = _committed(row, declarations)
            unit = _Back(key, progress, row, _publication(row, declaration, _park_path(store, row)), declaration,
                         row["restore_native"], _held_start(row, key, row["restore_native"]))
        except (OSError, ValueError, RuntimeError):
            continue
        if unit.held:
            if unit.held["service"] in services or unit.held["service_hold"].exists():
                continue  # two holds in one place
            services.add(unit.held["service"])
        units.append(unit)
    return units


def _restore_together(store, record, chosen, adapter, snapshot):
    declarations = current_git_declarations(snapshot, "Linux")
    units = _units_back(store, record, chosen, adapter, declarations)

    def restored(done):
        for unit in done:
            unit.progress.pop(_ASKED_TOGETHER, None)
            unit.progress.update(restore="done", tried=this_run(record))
            record_coverage(record, "restored", unit.key)
        store.save(record)

    for unit in units:
        unit.progress["restore"] = "files"
        if not unit.new:
            unit.progress["publication"] = hashlib.sha256(unit.content).hexdigest()
    store.save(record)
    for unit in units:
        if unit.new:
            _forget_last_run(unit.row)
            _publish_added(unit.progress, unit.row, unit.content)
            continue
        _publish(unit.row, unit.declaration, unit.content, _park_path(store, unit.row))
        unit.progress["publication_complete"] = True
        if unit.key.endswith(".timer"):
            record_coverage(record, "installing_hold", unit.key)
    store.save(record)
    held = [unit for unit in units if unit.held]
    for unit in held:
        _write_holds(unit.held)
    _reload_manager(adapter, "the units of this update")
    if held:
        loaded = _held_pairs(adapter, held)
        units = [unit for unit in units if not unit.held or [each["DropInPaths"].split() for each in loaded[unit.key]]
                 == [[str(unit.held["service_hold"])], [str(unit.held["timer_hold"])]]]
    if new := [unit for unit in units if unit.new]:
        _prove_added(new, adapter, snapshot, declarations)
        restored([unit for unit in new if not unit.key.endswith(".timer") and unit.desired.endswith(" inactive")])
        units = [unit for unit in units if not unit.new or unit.key.endswith(".timer") and " loaded " in unit.desired]
    for unit in units:
        if unit.new:
            unit.desired = " ".join([*unit.desired.split()[:2], "active"])
        if unit.held:
            record_coverage(record, "hold_loaded", unit.key)
        record_coverage(record, "resuming", unit.key)
        unit.progress.update({"restore": "pending", _ASKED_TOGETHER: True})
        unit.progress.pop("service_back", None)
    store.save(record)
    if not units:
        return
    answers = adapter.activation_resume_each([(unit.file, unit.key, unit.desired) for unit in units], timeout=60)
    if len(answers) != len(units):
        return
    back = [unit for unit, resumed in zip(units, answers) if resumed]
    restored([unit for unit in back if not unit.held])
    held = [unit for unit in back if unit.held]
    _wait_for_marks([unit.held for unit in held])
    if held := [unit for unit in held if _hold_mark(unit.held["mark"])]:
        restored(_release_together(store, record, held, adapter))


def _prove_added(units, adapter, snapshot, declarations):
    """As in ``_restore_added``: the canonical inventory proves these new units' bindings, a timer's with its service.
    ``desired`` is then what each reads as."""
    names = {name for unit in units for name in (unit.key, unit.row["declaration"]["service"]) if name}
    collect_enrollment(Path(snapshot["data_root"]), declarations,
                       adapter=adapter.one_pass(adapter.catalog()) if hasattr(adapter, "one_pass") else adapter,
                       only_names=frozenset(names)).require_complete()
    asks = [("state", unit.file, unit.key) for unit in units]
    seen = _look_each(adapter, asks)
    for unit, ask in zip(units, asks):
        unit.desired = str(seen.get(ask, ""))


def _release_together(store, record, units, adapter):
    """``_release_held_start`` for these timers, each one with its mark. Those that then run without a hold."""
    for unit in units:
        record_coverage(record, "hold_marked", unit.key)
        record_coverage(record, "releasing", unit.key)
    store.save(record)
    for unit in units:
        _remove_holds(unit.held)
    _reload_manager(adapter, "the units of this update")
    properties = _held_pairs(adapter, units)
    done = []
    for unit in units:
        job, schedule = properties[unit.key]
        if str(unit.held["service_hold"]) in job["DropInPaths"].split() or schedule.get("ActiveState") != "active":
            continue
        unit.held["mark"].unlink(missing_ok=True)
        if not job["DropInPaths"] and _is_clear(unit.row, job, schedule):
            record_coverage(record, "released", unit.key)
        done.append(unit)
    return done


def _held_pairs(adapter, units):
    """What one read says of each held timer: (its service's properties, its own)."""
    names = [name for unit in units for name in (unit.held["service"], unit.key)]
    blocks = _timer_properties(adapter, "the units of this update", *names).split("\n\n")
    if len(blocks) != len(names):
        raise UpdateError("held unit properties are not exact")
    read = [_hold_properties(name, block) for name, block in zip(names, blocks)]
    return {unit.key: pair for unit, pair in zip(units, zip(read[::2], read[1::2]))}


def restore_consumer(store, key, adapter, current_snapshot, *, ask=False):
    """Put one unit back as it was. With `ask`, a bot's start (`asks_first`) is only asked for, and it stays "pending":
    the next call for it then watches that start, as it does for one that an earlier run was cut off at."""
    record, progress, row = _row(store, key)
    if row.get("switch") == "off":
        return progress if progress.get("restore") == "done" else _turn_off(store, record, progress, row, adapter)
    asked, retry = progress.get("stop_asked"), progress.get("restore") in ("files", "pending")
    # Until the unit is back on Linux, a missing file means that this update parked it.
    back = retry and row["disposition"] == "running" and (
        row["manager"] == "Darwin" or progress.get("publication_complete"))
    if row["bot_binding"] and row["installed"] and (asked or back):
        from .stop_record import read_stop
        from .stop_request import request_path
        if _stop_carried_out(adapter, row, key):
            # Publishing the unit again would revive the bot. One that is only parked has to be put
            # back for its stop to end.
            progress.update(restore="done", stop_asked=True)
            store.save(record)
            return progress
        if (asked and retry and read_stop(Path(row["bot_binding"][0])) is None
                and not request_path(store.root, row["bot_binding"][1]).exists()
                and _bot_runs(adapter, row, Path(_file(row)), key)[0]):
            # Somebody has started the bot since: it runs, so nothing is left to restore.
            progress.update(restore="done", outcome=STARTED_SINCE)
            store.save(record)
            return progress
    if asked:  # restored as a bot that was stopped before (update_operation.py)
        row = {**row, "disposition": "stopped"}
    if row.get("kind") == "added":
        return _restore_added(store, record, progress, row, adapter, current_snapshot, ask)
    if row.get("preserved_mask"):
        if progress.get("restore") != "done":
            _preserved_mask_quiet(row, adapter)
            progress["outcome"] = _PAUSED
            # The update's own work on this unit ends here: it publishes nothing
            # over the mask, so the schedules still restore after it. A bot left
            # paused is reported apart, below.
            progress["restore"] = "done"
            if row["bot_binding"]:
                # Saved with "done", so a pass cut off before the bot is read
                # leaves it to the next pass, whose read replaces or clears this.
                progress["restore_error"] = "this update left the bot paused and has not read it since"
            store.save(record)
        if row["bot_binding"]:
            return _paused_bot_decided(store, key, adapter)
        return progress
    if not row["installed"]:
        progress["restore"] = "done"
        store.save(record)
        return progress
    if key.endswith(".timer") or row["manager"] == "Darwin" and row["scheduled"]:
        _assert_after_services(record, row)
    declaration = _committed(row, current_git_declarations(current_snapshot, row["manager"]))
    source = Path(_file(row))
    # Parked under the frozen intent, which ``row`` may no longer equal (``stop_asked`` above).
    parked = _park_path(store, progress["intent"])
    if progress.get("restore") is None:
        progress["restore"] = "files"
        store.save(record)
    candidate = _publication(row, declaration, parked)
    if progress["restore"] == "files":
        progress["publication"] = hashlib.sha256(candidate).hexdigest()
        store.save(record)
        _publish(row, declaration, candidate, parked)
        progress["publication_complete"] = True
        if row["manager"] == "Linux" and key.endswith(".timer"):
            record_coverage(record, "installing_hold", key)
        store.save(record)
    if is_unit_template(key):
        progress["restore"] = "done"
        store.save(record)
        return progress
    restored = dict(row)
    restored["generated"] = dict(row["generated"])
    restored["generated"]["content"] = {"base64": base64.b64encode(candidate).decode()}
    restored["declaration"] = dict(row["declaration"])
    restored["declaration"]["environment"] = getattr(declaration, "environment", row["declaration"]["environment"])
    defer_load = row.get("defer_native_load", False)
    launches_at_load = False
    if row["manager"] == "Darwin" and not row["scheduled"]:
        import plistlib
        policy = plistlib.loads(candidate)
        was_stopped = (row["disposition"] == "stopped" if row["bot_binding"]
                       else row["saved_native"].endswith(" inactive"))
        launches_at_load = bool(policy.get("RunAtLoad") or policy.get("KeepAlive"))
        defer_load = was_stopped and launches_at_load
    if defer_load:
        _darwin(adapter, restored)
        observed = str(observe_unit_state(adapter, source, key))
        if observed != "unchanged unloaded inactive":
            raise UpdateError("previously stopped launchd consumer is not unloaded and inactive")
        progress["outcome"] = "stopped, deferred native load"
        progress["restore"] = "done"
        store.save(record)
        return progress
    desired = row["restore_native"]
    if row["bot_binding"] and row["disposition"] != "running":
        desired = " ".join(desired.split()[:2] + ["inactive"])
    held = _held_start(row, key, desired)
    observed = _activation_snapshot(adapter, source, key)
    if progress["restore"] == "pending" and progress.pop(_ASKED_TOGETHER, None):
        if not held or held["timer_hold"].exists() and held["service_hold"].exists():
            # As it reads says too little: its file hides a mask that is still there. A hold that stands is not written
            # anew, which would drop the mark of a start that did come, and none would follow.
            store.save(record)
            _activate(adapter, row, source, saved=desired)
            if held:
                _await_held_elapse(adapter, row, held)
            observed = _activation_snapshot(adapter, source, key)
        elif observed != desired:
            progress["restore"] = "files"
    if progress["restore"] == "files":
        _darwin(adapter, restored)
        if row["bot_binding"] and row["disposition"] == "running":
            if _started_since(store, record, progress, row, adapter, source, observed):
                return progress
            _prepare_bot_readiness(store, record, progress, row, adapter, current_snapshot["data_root"])
        if held:
            _hold_start(adapter, row, held)
            record_coverage(record, "hold_loaded", key)
        record_coverage(record, "resuming", key)
        _start_pending(store, record, progress)
        # The resume starts a running bot on Linux (its unit saved active) and
        # on launchd when the definition launches at load.
        running = bool(row["bot_binding"]) and row["disposition"] == "running"
        _activate(adapter, row, source, saved=desired,
                  starts=running and (row["manager"] == "Linux" or launches_at_load),
                  ask=ask, timeout=unit_start_budget(source, source.read_bytes()))
        if ask:
            return progress
        if held:
            _await_held_elapse(adapter, row, held)
        observed = _activation_snapshot(adapter, source, key)
        if (row["manager"] == "Darwin" and not row["scheduled"]
                and (row["disposition"] == "running" or desired.endswith(" active"))
                and not (row["bot_binding"] and (policy.get("RunAtLoad") or policy.get("KeepAlive")))
                and observed.endswith(" inactive")):
            progress["start"] = "pending"
            store.save(record)
            _activate(adapter, row, source, starts=running, timeout=unit_start_budget(source, source.read_bytes()))
            observed = _activation_snapshot(adapter, source, key)
    if held:
        _release_held_start(adapter, row, source, held, store, record)
    expected = observed == desired
    if row["manager"] == "Darwin" and row["scheduled"]:
        expected = observed.split()[:2] == desired.split()[:2]
    if row["bot_binding"] and row["disposition"] == "running":
        _start_past_first_use(store, record, progress, row, adapter, current_snapshot["data_root"],
                              declaration.source, source)
        expected = _wait_bot_readiness(progress, row, adapter, current_snapshot["data_root"], source)
    if not expected:
        raise UpdateError("native restoration remains pending; observation only on retry")
    _darwin(adapter, restored)
    progress["restore"] = "done"
    record_coverage(record, "restored", key)
    store.save(record)
    return progress


# A restored timer must not run its job as catch-up. Started again in the same
# user manager, a timer counts from its previous start on the systemd versions
# upstream issue #31231 names (Debian 12's 252.39 among them), so every
# calendar time since then runs its job at once; a Persistent=true timer counts
# from its last run, so a time missed while the update held it runs at once
# too. So a timer restored to running starts held:
# runtime drop-ins give the timer one elapse at once (OnActiveSec=, without its
# accuracy window or random delay), and give its service an ExecCondition= that
# marks that elapse and skips the job. The elapse becomes the timer's last
# trigger, so its calendar continues from the restore. The hold goes once the
# mark is seen. A hold whose mark never comes stays, so the service skips every
# run, and the restore reports the timer until a pass sees a mark and releases it.
_HELD_START = "claudlobby-update-held-start.conf"
_HELD_START_WAIT_S = 30


def _held_start(row, key, desired):
    """The hold for a Linux timer restored to running; None for anything else."""
    import re
    if row["manager"] != "Linux" or not key.endswith(".timer") or desired.split()[-1] != "active":
        return None
    service = row["declaration"].get("service")
    if not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", service):
        raise UpdateError("restored timer names no exact service")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if (not re.fullmatch(r"(/[A-Za-z0-9_.@-]+)+", str(runtime)) or runtime.is_symlink()
            or not runtime.is_dir() or runtime.stat().st_uid != os.getuid()):
        raise UpdateError("timer hold runtime directory is not this user's")
    units = runtime / "systemd" / "user"
    return {"service": service, "timer_hold": units / f"{key}.d" / _HELD_START,
            "service_hold": units / f"{service}.d" / _HELD_START,
            "mark": runtime / "claudlobby-update-held-start" / service}


def _timer_properties(adapter, target, *names, timeout=30):
    from .standalone.supervisor import SupervisorRefused
    try:
        result = adapter.properties(*names, timeout=timeout)
    except (OSError, subprocess.SubprocessError, SupervisorRefused) as exc:
        raise RuntimeEvidenceError("svc_inventory_properties", target, "native observation failed or timed out") from exc
    if result.returncode:
        raise RuntimeEvidenceError("svc_inventory_properties", target, f"native refusal ({result.returncode})")
    return result.stdout.strip()


def _drop_ins(adapter, row, unit):
    props = _hold_properties(unit, _timer_properties(adapter, row["target"], unit))
    return props["DropInPaths"].split()


def _hold_properties(unit, block):
    from .standalone.supervision_inventory import _key_values
    props = _key_values(block.splitlines())
    if props.get("Id") != unit or "DropInPaths" not in props:
        raise UpdateError("held unit properties are not exact")
    return props


def _is_clear(row, job, schedule):
    """Whether this timer and its service run from their own files alone, as the service manager has them loaded."""
    installed = Path(_file(row))
    return (schedule.get("FragmentPath") == str(installed)
            and job.get("FragmentPath") == str(installed.with_name(job["Id"]))
            and schedule.get("ActiveState") == "active" and not schedule["DropInPaths"]
            and all(unit.get("LoadState") == "loaded" and unit.get("NeedDaemonReload") == "no"
                    for unit in (job, schedule)))


def _released_drop_ins(adapter, row, service, observe_timer):
    """Use one native read for both definitions. Always enforce the service check."""
    if observe_timer:
        timer = row["target"]
        try:
            blocks = _timer_properties(adapter, row["target"], service, timer, timeout=1).split("\n\n")
            if len(blocks) == 2:
                job = _hold_properties(service, blocks[0])
                schedule = _hold_properties(timer, blocks[1])
                return job["DropInPaths"].split(), _is_clear(row, job, schedule)
        except (OSError, RuntimeError, ValueError):
            pass
    # A missing or malformed joint answer proves neither identity. The
    # original service-only read retains its own full budget and authority.
    return _drop_ins(adapter, row, service), False


def _write_hold(path, text):
    if path.parent.is_symlink():
        raise UpdateError("timer hold directory is redirected")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".update-hold-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _hold_mark(mark):
    if mark.parent.is_symlink():
        raise UpdateError("timer hold mark directory is redirected")
    try:
        info = mark.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size:
        raise UpdateError("timer hold mark differs")
    return True


def _write_holds(held):
    mark = held["mark"]
    if _hold_mark(mark):
        mark.unlink(missing_ok=True)
    mark.parent.mkdir(mode=0o700, exist_ok=True)
    _write_hold(held["timer_hold"], "[Timer]\nOnActiveSec=1us\nAccuracySec=1us\nRandomizedDelaySec=0\n")
    _write_hold(held["service_hold"], f"[Service]\nExecCondition=\nExecCondition=/bin/sh -c ': >{mark}; exit 1'\n")


def _hold_start(adapter, row, held):
    """Write both drop-ins and load them before the timer starts."""
    _write_holds(held)
    _reload_manager(adapter, row["target"])
    if _drop_ins(adapter, row, held["service"]) != [str(held["service_hold"])]:
        raise UpdateError("restored timer's service did not load its hold")


def _wait_for_marks(held):
    """Until each of these timers has taken its held start, or for as long as that may take."""
    deadline = time.monotonic() + _HELD_START_WAIT_S
    while not all(each["mark"].exists() for each in held) and time.monotonic() < deadline:
        time.sleep(0.05)


def _await_held_elapse(adapter, row, held):
    """The started timer's one elapse, marked by its held service."""
    if _drop_ins(adapter, row, row["target"]) != [str(held["timer_hold"])]:
        raise UpdateError("restored timer has not taken its held start: its hold did not load")
    _wait_for_marks([held])
    if not held["mark"].exists():
        raise UpdateError("restored timer has not taken its held start; its service stays held")


def _remove_holds(held):
    for path in (held["timer_hold"], held["service_hold"]):
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except OSError:
            pass  # the directory holds another drop-in


def _release_held_start(adapter, row, source, held, store, record):
    """Remove the hold once its elapse is marked, or while the timer is not running."""
    timer_hold, service_hold, mark = held["timer_hold"], held["service_hold"], held["mark"]
    marked = _hold_mark(mark)
    if not (timer_hold.exists() or service_hold.exists()
            or str(service_hold) in _drop_ins(adapter, row, held["service"])
            or str(timer_hold) in _drop_ins(adapter, row, row["target"])):
        # A lost reload reply can leave the pending timer's skip mark behind.
        # Finish cleanup without inferring when release occurred or reloading.
        if marked:
            mark.unlink(missing_ok=True)
        return
    if (not marked and _activation_snapshot(adapter, source, row["target"]).split()[-1] == "active"):
        raise UpdateError("restored timer has not taken its held start; its service stays held")
    # Capture the skip before removing its only witness. A marked trigger
    # can be synthetic. It proves neither a missed schedule nor a job run.
    if marked:
        record_coverage(record, "hold_marked", row["target"])
    if record_coverage(record, "releasing", row["target"]):
        store.save(record)
    _remove_holds(held)
    _reload_manager(adapter, row["target"])
    service_drop_ins, timer_clear = _released_drop_ins(
        adapter, row, held["service"], marked and record.get("coverage"))
    if str(service_hold) in service_drop_ins:
        raise UpdateError("released timer hold is still loaded")
    mark.unlink(missing_ok=True)
    if not service_drop_ins and timer_clear:
        record_coverage(record, "released", row["target"])


def observe_added_absence(row, adapter):
    """Prove an approved new target is absent; no saved state is invented."""
    manager, domain, directories, names, loaded = _catalog(adapter.catalog())
    source = Path(row["declaration"]["source"])
    installed = Path(row["destination"])
    if manager != row["manager"] or installed.parent not in directories:
        raise UpdateError("added native placement differs from observed manager/search path")
    if manager == "Darwin" and row["target"].rsplit("/", 1)[0] != domain:
        raise UpdateError("added native domain differs from observed domain")
    taken = (f"the service {row['target'].rsplit('/', 1)[-1]} is already there on this account: another installation has it, "
             "or left it behind")
    if any((directory / source.name).exists() or (directory / source.name).is_symlink() for directory in directories):
        raise UpdateError(taken)
    if source.name in names or source.name in loaded or (is_unit_template(source.name) and any(
            name.startswith(source.name.split("@", 1)[0] + "@") for name in loaded)):
        raise UpdateError(taken)
    if [str(item) for item in directories] != row["search_directories"]:
        raise UpdateError("added native search path changed")
    binding = row["bot_binding"]
    socket = Path(binding[2]) / f"tmux-{os.getuid()}" / binding[1] if binding else None
    return assert_native_absent(adapter, manager=manager, domain=row["domain"], target=row["target"],
                                installed_file=installed, search_directories=directories,
                                socket_path=socket).details


def _freeze_added(snapshot, adapter, directory, declaration, item, content, paired):
    from .stop_record import read_stop
    import plistlib

    source = declaration.source
    manager, domain, directories, _, _ = _catalog(adapter.catalog())
    placement = snapshot.get("supervision")
    if (placement is None or placement != {"manager": manager, "domain": domain, "directory": str(directory)}
            or directory not in directories or not directory.is_dir() or directory.stat().st_uid != os.getuid()
            or directory / source.name == source):
        raise UpdateError("new native consumer requires exact committed placement")
    if hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise UpdateError("added staged native definition changed")
    target = domain + "/" + source.stem if manager == "Darwin" else source.name
    plist = plistlib.loads(content) if manager == "Darwin" else {}
    scheduled = (source.name in paired or source.suffix == ".timer" if manager == "Linux" else
                 any(key in plist for key in ("StartCalendarInterval", "StartInterval")))
    if scheduled and manager == "Darwin" and (plist.get("RunAtLoad") or plist.get("KeepAlive")):
        raise UpdateError("new schedule would execute during native load")
    row = {"kind": "added", "target": target, "manager": manager, "domain": domain, "installed": [],
           "phase": item["phase"], "scheduled": scheduled, "bot_binding": None,
           "disposition": "resident", "declaration": {"source": str(source), "scope": item["scope"],
           "working_directory": item["working_directory"], "environment": list(declaration.environment),
           "fleet": item["fleet"], "bot": item["bot"], "service": item["service"]},
           "destination": str(directory / source.name), "search_directories": [str(item) for item in directories],
           "candidate": {"sha256": item["sha256"],
           "mode": item["mode"], "content": {"base64": base64.b64encode(content).decode()}},
           "enroll": item["enroll"], "enabled": True, "run_at_load": bool(plist.get("RunAtLoad"))}
    if item["scope"] == "bot":
        tmpdir = dict(declaration.environment).get("TMUX_TMPDIR")
        if not tmpdir or not Path(tmpdir).is_absolute():
            raise UpdateError("added bot has no explicit private tmux directory")
        row["bot_binding"] = [item["working_directory"], source.stem, tmpdir]
        row["disposition"] = "uninstalled" if read_stop(Path(item["working_directory"])) else "running"
        if row["disposition"] == "uninstalled":
            row["enroll"] = False
    if manager == "Darwin":
        row["enabled"] = adapter.disabled(domain).get(source.stem) != "disabled"
    else:
        wanted = _wanted_by(content, source, paired)
        row["enablement"] = _enablement({"installed": row["destination"], "original": False}, wanted, {})
    row["absence"] = observe_added_absence(row, adapter)
    return row


def _forget_last_run(row):
    """Drop what systemd keeps of a persistent timer's last run when this new unit is a timer that is turned on. Without
    it the timer starts counting now; with it, a time that passed while the job was off would run at once. Before its
    file is there: a computer that restarts from then on starts the timer itself."""
    if row.get("switch") == "on" and row["target"].endswith(".timer"):
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        (data / "systemd/timers" / f"stamp-{row['target']}").unlink(missing_ok=True)


def _added(row, declarations):
    """A new unit's committed declaration, and its approved bytes."""
    source, candidate = Path(row["declaration"]["source"]), row["candidate"]
    declaration = next((item for item in declarations if item.source == source), None)
    content = _content(candidate)
    if (declaration is None or str(declaration.working_directory) != row["declaration"]["working_directory"]
            or list(declaration.environment) != [tuple(item) for item in row["declaration"]["environment"]]
            or source.read_bytes() != content or hashlib.sha256(content).hexdigest() != candidate["sha256"]
            or source.stat().st_mode & 0o777 != candidate["mode"]):
        raise UpdateError("added native definition differs from committed candidate")
    return declaration, content


def _publish_added(progress, row, content):
    """Put a new unit's file and what enables it in their places, or see that they are there."""
    installed, candidate = Path(row["destination"]), row["candidate"]
    if installed.exists() or installed.is_symlink():
        if installed.is_symlink() or installed.read_bytes() != content or installed.stat().st_mode & 0o777 != candidate["mode"]:
            raise UpdateError("added installed native definition changed")
    else:
        if progress["restore"] != "files":
            raise UpdateError("published added native definition disappeared")
        fd, name = tempfile.mkstemp(prefix=".update-native-", dir=installed.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content); stream.flush(); os.fchmod(stream.fileno(), candidate["mode"]); os.fsync(stream.fileno())
            os.link(temporary, installed)  # Create only, never overwrite an unexpected node.
            _sync(installed.parent)
        finally:
            temporary.unlink(missing_ok=True)
    enablement = row.get("enablement")
    if enablement:
        link = Path(enablement["path"])
        if link.parent.resolve() != link.parent or link.parent.is_symlink():
            raise UpdateError("added enablement directory is redirected")
        link.parent.mkdir(mode=0o755, exist_ok=True)
        if not (link.exists() or link.is_symlink()):
            if progress["restore"] != "files":
                raise UpdateError("published added enablement disappeared")
            link.symlink_to(installed)
            _sync(link.parent)
        if not link.is_symlink() or os.readlink(link) != str(installed):
            raise UpdateError("added enablement link is foreign")


def _restore_added(store, record, progress, row, adapter, snapshot, ask=False):
    source, installed = Path(row["declaration"]["source"]), Path(row["destination"])
    candidates = current_git_declarations(snapshot, row["manager"])
    declaration, content = _added(row, candidates)
    if not row["enroll"]:
        observe_added_absence(row, adapter)
        progress.update(restore="done", outcome="left uninstalled")
        store.save(record)
        return progress
    if row["target"].endswith(".timer") or row["manager"] == "Darwin" and row["scheduled"]:
        _assert_after_services(record, row)
    if progress.get("restore") is None:
        observe_added_absence(row, adapter)
        progress["restore"] = "files"
        store.save(record)
    if progress["restore"] == "files" and row["manager"] == "Linux":
        _forget_last_run(row)
    _publish_added(progress, row, content)
    if row["manager"] == "Linux":
        _reload_manager(adapter, row["target"])
    # The canonical inventory proves effective bindings after publication too.
    # A timer's ownership and trigger proof also requires its restored service.
    selected = {source.name}
    if source.suffix == ".timer":
        selected.add(declaration.service)
    collect_enrollment(Path(snapshot["data_root"]), candidates, adapter=adapter,
                       only_names=frozenset(selected)).require_complete()
    if is_unit_template(row["target"]):
        progress["restore"] = "done"
        store.save(record); return progress
    observed = str(observe_unit_state(adapter, installed, row["target"]))
    should_start = row["enabled"] and not (row["manager"] == "Linux" and row["scheduled"] and source.suffix != ".timer")
    if progress["restore"] == "pending" and progress.pop(_ASKED_TOGETHER, None) and not observed.endswith(" active"):
        _forget_last_run(row)  # the start that was asked for has left a new one if it came
        progress["restore"] = "files"
    if (progress["restore"] == "files" and row["manager"] == "Linux" and source.suffix == ".timer"
            and observed.endswith(" loaded active")):
        _start_pending(store, record, progress)  # its file was there when the computer restarted, which started it
    if progress["restore"] == "files":
        if row["bot_binding"] and should_start:
            if _started_since(store, record, progress, row, adapter, installed, observed):
                return progress
            _prepare_bot_readiness(store, record, progress, row, adapter, snapshot["data_root"])
        _start_pending(store, record, progress)
        if row["manager"] == "Darwin" and row["enabled"]:
            _activate(adapter, row, installed, saved="unchanged loaded inactive",
                      starts=should_start and row["run_at_load"], timeout=unit_start_budget(source, content))
        elif should_start:
            _activate(adapter, row, installed, starts=True, ask=ask, timeout=unit_start_budget(source, content))
            if ask:
                return progress
        observed = str(observe_unit_state(adapter, installed, row["target"]))
    if row["manager"] == "Darwin" and should_start and not row["scheduled"] and not row["run_at_load"] and observed == "unchanged loaded inactive":
        if progress.get("start") is None:
            progress["start"] = "pending"; store.save(record)
            _activate(adapter, row, installed, starts=True, timeout=unit_start_budget(source, content))
            observed = str(observe_unit_state(adapter, installed, row["target"]))
    expected = (observed.endswith(" active") if should_start and not row["scheduled"] else
                observed.startswith("unchanged loaded ") if row["manager"] == "Darwin" and row["enabled"] else
                observed == "unchanged unloaded inactive" if row["manager"] == "Darwin" else
                observed.endswith(" active") if source.suffix == ".timer" else observed.endswith(" inactive"))
    if row["bot_binding"] and should_start:
        _start_past_first_use(store, record, progress, row, adapter, snapshot["data_root"], source, installed)
        expected = _wait_bot_readiness(progress, row, adapter, snapshot["data_root"], installed)
    if not expected:
        raise UpdateError("added consumer restoration pending; retry observes original native action")
    progress["restore"] = "done"
    store.save(record)
    return progress
