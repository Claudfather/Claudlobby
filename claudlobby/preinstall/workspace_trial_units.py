"""Fixed trial unit plan and effects for the Linux SYSTEM approval worker.

This component must be sealed into the root-owned SYSTEM artifact before use
on a host. Root must never import it from the selected user's installation.
The artifact supplies its existing trusted file and native manager primitives.
"""

from pathlib import Path
import os
import re
import tempfile

CONNECTOR = "claudlobby-workspace-connector"
ENTRY = "claudlobby-workspace-read-entry"
UNIT_DIR = Path("/etc/systemd/system")
CLI_RELATIVE = Path(".local/share/claudlobby-browser/install/bin/claudlobby")
CONFIG_RELATIVE = Path(".local/share/claudlobby-browser/data/state/plane/workspace-read-entry.json")
ENTRY_SOCKET = Path("/run") / ENTRY / "entry.sock"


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
               "RuntimeDirectoryMode=0700\n")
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


def _sync_unit_directory():
    fd = os.open(UNIT_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def apply_units(selection, phase, *, trusted_parents, read_file, inspect_unit, control_units):
    """Apply an approved plan under the existing SYSTEM worker lock.

    Call the connector phase before provider approval and the entry phase after
    owner enrollment has written the config. Remove only after ingress teardown.
    A manager error is a partial receipt for inspection, with no automatic retry.
    """
    connector, entry = CONNECTOR + ".service", ENTRY + ".service"
    if phase not in ("connector", "entry", "remove"):
        raise TrialUnitsRefused("invalid_trial_phase")
    plan = unit_plan(selection)
    names = (entry, connector) if phase == "remove" else ((connector,) if phase == "connector" else (entry,))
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
            with tempfile.NamedTemporaryFile(dir=UNIT_DIR, prefix=".claudlobby-trial-") as file:
                os.fchmod(file.fileno(), 0o644)
                file.write(plan[name])
                file.flush()
                os.fsync(file.fileno())
                os.link(file.name, path)
            _sync_unit_directory()
        control_units("daemon-reload")
        observed = inspect_unit(name)
        if (observed.get("DropInPaths") != "" or observed.get("FragmentPath") != str(path)
                or observed.get("LoadState") != "loaded"):
            raise TrialUnitsRefused("trial_unit_conflict")
        control_units("enable", "--now", name)
        if inspect_unit(name).get("ActiveState") != "active":
            raise TrialUnitsRefused("trial_unit_not_running")
    except FileExistsError:
        raise TrialUnitsRefused("trial_unit_conflict") from None
