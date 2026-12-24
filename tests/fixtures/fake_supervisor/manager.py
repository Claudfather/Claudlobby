"""Invoked under the native command's name, in a private directory."""

import json
from pathlib import Path
import sys

root = Path(__file__).parent
argv = [Path(__file__).name, *sys.argv[1:]]
with (root / "trace").open("a") as trace:
    print(json.dumps(argv), file=trace)
state = json.loads((root / "state.json").read_text())
operation = argv[{"systemctl": 2, "launchctl": 1, "busctl": -1}[argv[0]]]
if state.get("fail") == operation:
    sys.exit(1)
if operation == "list" and "after_bootstrap" in state:
    if any(json.loads(line)[1] == "bootstrap" for line in (root / "trace").read_text().splitlines()):
        operation = "after_bootstrap"
sys.stdout.write(state[operation])
