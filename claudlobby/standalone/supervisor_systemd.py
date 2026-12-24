"""Direct reads of the systemd user manager."""

from .supervision_inventory import _SYSTEMD_NAME, _show_blocks
from .supervisor import FailedUnits, Read, SupervisorRefused, UnitObservation


class Systemd:
    def __init__(self, read: Read):
        self.read = read

    def failed_units(self) -> FailedUnits:
        listing = self.read(["systemctl", "--user", "list-units", "--all", "--no-legend", "--no-pager",
                             "--plain", "--full", "--state=failed,activating,deactivating,reloading"])
        names = [line.split()[0] for line in listing.splitlines() if line.strip()]
        if not names:
            return FailedUnits("Linux", ())
        return parse_failed_units(self.read(["systemctl", "--user", "show",
            "--property=Id,ActiveState,SubState,Result,ExecMainStatus", "--", *names]))


def parse_failed_units(text: str) -> FailedUnits:
    if text and not text.endswith("\n"):
        raise SupervisorRefused("incomplete failed-unit output")
    units = []
    for _, block in _show_blocks(text):
        name, active = block.get("Id"), block.get("ActiveState")
        if not name or not active:
            raise SupervisorRefused("a systemctl show block has no Id or ActiveState")
        if not _SYSTEMD_NAME.fullmatch(name):
            raise SupervisorRefused("invalid systemd unit name")
        if active in ("active", "inactive"):
            continue
        # Ownership is established by the committed manifest. Unknown states
        # refuse the sweep only when the unit belongs to this installation.
        state = "failed" if active == "failed" else (
            "running" if active in ("activating", "deactivating", "reloading") else "unknown")
        fields = ("ActiveState", "SubState", "Result", "ExecMainStatus")
        units.append(UnitObservation(name, state, " ".join(f"{k}={block[k]}" for k in fields if k in block)))
    return FailedUnits("Linux", tuple(units))
