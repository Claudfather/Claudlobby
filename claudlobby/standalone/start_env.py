"""Read startup settings as data and leave skipped locations for the fleet pulse."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "standalone"

from .env_files import read, tier_rows

SKIPPED = ".start-env-skipped"


def _report(bot: Path, skipped: list[str]) -> None:
    """One identifier across retries, renewed only after a clean start read."""
    marker = bot / "data" / SKIPPED
    if not skipped:
        try:
            marker.unlink()
        except FileNotFoundError:
            return
        print("start: .env assignments recovered", file=sys.stderr)
        return
    marker.parent.mkdir(exist_ok=True)
    try:
        incident = marker.read_text().partition(" ")[0]
    except FileNotFoundError:
        incident = str(uuid4())
    with tempfile.NamedTemporaryFile(mode="w", dir=marker.parent, delete=False) as pending:
        try:
            pending.write(f"{incident} {skipped[0]} {len(skipped)}\n")
            pending.close()
            os.replace(pending.name, marker)
        except BaseException:
            Path(pending.name).unlink(missing_ok=True)
            raise


def startup_environment(home: Path, root: Path, fleet: Path | None, bot: Path) -> dict[str, str]:
    values = {}
    skipped = []
    for row in tier_rows(home, root, fleet, bot):
        if row.exists:
            lines = []
            values.update(read(row.path, skipped=lines))
            for line in lines:
                print(f"start: {row.path}:{line}: skipped unsupported assignment", file=sys.stderr)
                skipped.append(f"{row.tier}:{line}")
    try:
        _report(bot, skipped)
    except (OSError, ValueError) as exc:
        print(f"start: cannot report .env state ({type(exc).__name__})", file=sys.stderr)
    return values


if __name__ == "__main__":
    home, root, fleet, bot = sys.argv[1:]
    for key, value in startup_environment(Path(home), Path(root), Path(fleet) if fleet else None, Path(bot)).items():
        print(f"{key}={value}")
    print()  # Only a complete read ends in an empty record.
