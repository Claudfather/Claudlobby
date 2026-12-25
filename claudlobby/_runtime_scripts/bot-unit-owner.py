#!/usr/bin/env python3
"""Legacy shell entry point for the standalone unit ownership reader."""

from pathlib import Path
import runpy
import sys


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: bot-unit-owner.py <unit-file> <expected-bot-dir>", file=sys.stderr)
        sys.exit(3)
    reader = Path(__file__).resolve().parents[1] / "standalone" / "unit_owner.py"
    sys.exit(runpy.run_path(str(reader))["read_owner"](*sys.argv[1:]))
