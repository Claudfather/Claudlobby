"""Direct reads of the selected launchd domain."""

import os
import re

from .supervision_inventory import InventoryError, _launchd_header, _launchd_row
from .supervisor import FailedUnits, Read, SupervisorRefused, UnitObservation, UnitRef, UnitState


class Launchd:
    def __init__(self, read: Read):
        self.read = read

    def state(self, unit: UnitRef) -> UnitState:
        domain, _, label = unit.target.rpartition("/")
        if (not os.path.isabs(unit.file) or os.path.basename(unit.file) != label + ".plist"
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label)):
            raise SupervisorRefused("invalid launchd job or installed path")
        uid = self.read(["launchctl", "manageruid"]).rstrip("\n")
        if not re.fullmatch("[0-9]+", uid):
            raise SupervisorRefused("unknown launchd manager UID")
        manager = self.read(["launchctl", "managername"]).rstrip("\n")
        if (domain, manager) not in ((f"gui/{uid}", "Aqua"), (f"user/{uid}", "Background")):
            raise SupervisorRefused("launchd domain differs from target")
        lines = self.read(["launchctl", "list"]).rstrip("\n").split("\n")
        if not _launchd_header(lines[0]):
            raise SupervisorRefused("invalid launchctl list header")
        state = UnitState("unchanged", "unloaded", "inactive")
        for line in lines[1:]:
            try:
                pid, _, name = _launchd_row(line)
            except InventoryError as exc:
                raise SupervisorRefused(str(exc)) from exc
            if pid != "-" and int(pid) <= 1:
                raise SupervisorRefused("invalid launchd job PID")
            if name == label:
                if state.load == "loaded":
                    raise SupervisorRefused("duplicate launchd job")
                state = UnitState("unchanged", "loaded", "inactive" if pid == "-" else "active")
        return state

    def failed_units(self) -> FailedUnits:
        return parse_failed_units(self.read(["launchctl", "list"]))


def parse_failed_units(text: str) -> FailedUnits:
    if text and not text.endswith("\n"):
        raise SupervisorRefused("incomplete failed-unit output")
    lines = text.splitlines()
    # A later header could hide earlier failed jobs and close their incidents.
    if not lines or not _launchd_header(lines[0]):
        raise SupervisorRefused("launchctl list printed no header at the start")
    units = []
    for line in lines[1:]:
        pid, status, label = _launchd_row(line)
        if status != "0":
            units.append(UnitObservation(label, "failed" if pid == "-" else "running",
                f"last exit status {status}" + ("" if pid == "-" else f", running as pid {pid}")))
    return FailedUnits("Darwin", tuple(units))
