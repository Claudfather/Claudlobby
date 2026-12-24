"""Direct reads of the selected launchd domain."""

from .supervision_inventory import _launchd_header, _launchd_row
from .supervisor import FailedUnits, Read, SupervisorRefused, UnitObservation


class Launchd:
    def __init__(self, read: Read):
        self.read = read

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
