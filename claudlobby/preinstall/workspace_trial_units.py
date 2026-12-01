"""Fixed trial unit plan and effects for the Linux SYSTEM approval worker.

This component must be sealed into the root-owned SYSTEM artifact before use
on a host. Root must never import it from the selected user's installation.
The artifact supplies its existing trusted file and native manager primitives.
"""

from pathlib import Path
import ctypes
import os
import re
import stat
import tempfile

CONNECTOR = "claudlobby-workspace-connector"
ENTRY = "claudlobby-workspace-read-entry"
UNIT_DIR = Path("/etc/systemd/system")
CONNECTOR_STATE = Path("/var/lib") / CONNECTOR
CLI_RELATIVE = Path(".local/share/claudlobby-browser/install/bin/claudlobby")
CONFIG_RELATIVE = Path(".local/share/claudlobby-browser/data/state/owner/workspace-read-entry.json")
ENTRY_SOCKET = Path("/run") / ENTRY / "entry.sock"
TRIAL_PHASES = {"workspace-connector-start": "connector", "workspace-entry-start": "entry",
                "workspace-trial-remove": "remove"}


class TrialUnitsRefused(ValueError):
    """Stable refusal for the SYSTEM worker to retain in its receipt."""


def unit_plan(selection):
    """Build fixed bytes from an already admitted Linux SYSTEM selection."""
    uid, gid, home = (selection[key] for key in ("uid", "gid", "home"))
    if (any(type(value) is not int or not 0 < value < 2**32 - 1 for value in (uid, gid))
            or type(home) is not str or not re.fullmatch(r"/[A-Za-z0-9_./-]{1,178}", home)
            or str(Path(home)) != home or ".." in Path(home).parts):
        raise TrialUnitsRefused("invalid_trial_account")
    home = Path(home)
    service = (f"[Service]\nType=exec\nUser={uid}\nGroup={gid}\nNoNewPrivileges=yes\n"
               "CapabilityBoundingSet=\nUMask=0077\nRestart=on-failure\nRestartSec=5s\n"
               "RuntimeDirectoryMode=0700\nTimeoutStartSec=20s\nTimeoutStopSec=20s\n")
    install = "\n[Install]\nWantedBy=multi-user.target\n"
    connector = ("[Unit]\nDescription=Claudlobby workspace trial connector\n"
                 "After=network-online.target\nWants=network-online.target\n\n"
                 + service + f"RuntimeDirectory={CONNECTOR}\nStateDirectory={CONNECTOR}\n"
                 "StateDirectoryMode=0700\n"
                 f"ExecStart=/usr/sbin/tailscaled --tun=userspace-networking --port=0 "
                 f"--state=/var/lib/{CONNECTOR}/tailscaled.state --socket=/run/{CONNECTOR}/tailscaled.sock\n"
                 + install)
    entry = ("[Unit]\nDescription=Claudlobby workspace read entry\n"
             f"Requires={CONNECTOR}.service\nAfter={CONNECTOR}.service\n"
             f"ConditionPathExists={home / CONFIG_RELATIVE}\n\n"
             + service + f"RuntimeDirectory={ENTRY}\n"
             f"ExecStart={home / CLI_RELATIVE} host owner serve-workspace-read-entry "
             f"--config {home / CONFIG_RELATIVE} --socket {ENTRY_SOCKET}\n" + install)
    return {CONNECTOR + ".service": connector.encode(), ENTRY + ".service": entry.encode()}


def _publish_unit(source, target):
    # Ubuntu's renameat2 either atomically publishes one inode or refuses
    # an occupied destination. A crash cannot leave a two-link unit.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _sync_unit_directory():
    fd = os.open(UNIT_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inspect_units(selection, *, trusted_parents, read_file, inspect_unit):
    trusted_parents(CONNECTOR_STATE)
    try:
        state = CONNECTOR_STATE.lstat()
    except FileNotFoundError:
        pass
    else:
        if (not stat.S_ISDIR(state.st_mode) or stat.S_IMODE(state.st_mode) != 0o700 or
                (state.st_uid, state.st_gid) != (selection["uid"], selection["gid"])):
            raise TrialUnitsRefused("trial_connector_state_conflict")
    plan = unit_plan(selection)
    present = {}
    for name, expected in plan.items():
        path = UNIT_DIR / name
        trusted_parents(path)
        try:
            data = read_file(path, mode=0o644)
        except FileNotFoundError:
            data = None
        if data is not None and data != expected:
            raise TrialUnitsRefused("trial_unit_conflict")
        present[name] = data is not None
        observed = inspect_unit(name)
        shape = (observed.get("LoadState"), observed.get("FragmentPath"))
        expected_shapes = {("not-found", "")}
        if present[name]:
            expected_shapes.add(("loaded", str(path)))
        if observed.get("DropInPaths") != "" or shape not in expected_shapes:
            raise TrialUnitsRefused("trial_unit_conflict")
    return present


def apply_units(selection, phase, *, trusted_parents, read_file, inspect_unit, control_units):
    """Apply an approved plan under the existing SYSTEM worker admission.

    Call the connector phase before provider approval and the entry phase after
    owner enrollment has written the config. Remove only after ingress teardown.
    A manager error is a partial receipt for inspection, with no automatic retry.
    """
    connector, entry = CONNECTOR + ".service", ENTRY + ".service"
    if phase not in ("connector", "entry", "remove"):
        raise TrialUnitsRefused("invalid_trial_phase")
    plan = unit_plan(selection)
    names = (entry, connector) if phase == "remove" else ((connector,) if phase == "connector" else (entry,))
    present = inspect_units(selection, trusted_parents=trusted_parents, read_file=read_file,
                            inspect_unit=inspect_unit)
    if phase == "entry" and (not present[connector] or inspect_unit(connector).get("ActiveState") != "active"):
        raise TrialUnitsRefused("trial_connector_not_running")
    try:
        if phase == "remove":
            for name in names:
                if present[name]:
                    control_units("disable", "--now", name)
                    if inspect_unit(name).get("ActiveState") not in ("inactive", "failed"):
                        raise TrialUnitsRefused("trial_unit_still_running")
            for name in names:
                if present[name]:
                    path = UNIT_DIR / name
                    if read_file(path, mode=0o644) != plan[name]:
                        raise TrialUnitsRefused("trial_unit_conflict")
                    path.unlink()
            if any(present.values()):
                _sync_unit_directory()
                control_units("daemon-reload")
            return
        name = names[0]
        path = UNIT_DIR / name
        if not present[name]:
            fd, temporary = tempfile.mkstemp(dir=UNIT_DIR, prefix=".claudlobby-trial-")
            try:
                with os.fdopen(fd, "wb") as file:
                    os.fchmod(file.fileno(), 0o644)
                    file.write(plan[name])
                    file.flush()
                    os.fsync(file.fileno())
                _publish_unit(temporary, path)
                _sync_unit_directory()
            finally:
                Path(temporary).unlink(missing_ok=True)
        control_units("daemon-reload")
        observed = inspect_unit(name)
        if (observed.get("DropInPaths") != "" or observed.get("FragmentPath") != str(path)
                or observed.get("LoadState") != "loaded"):
            raise TrialUnitsRefused("trial_unit_conflict")
        control_units("enable", "--now", name)
        if phase == "entry" and observed.get("ActiveState") == "active":
            control_units("restart", name)
        if inspect_unit(name).get("ActiveState") != "active":
            raise TrialUnitsRefused("trial_unit_not_running")
    except FileExistsError:
        raise TrialUnitsRefused("trial_unit_conflict") from None
