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
if operation == "show" and argv[3] == "--property=KillMode,KillSignal,SendSIGKILL":
    operation = "child_policy"
if state.get("fail") == operation:
    sys.exit(1)
if operation in ("show", "list"):
    for line in (root / "trace").read_text().splitlines():
        previous = json.loads(line)
        action = previous[2] if previous[0] == "systemctl" else previous[1]
        if "after_" + action in state:
            operation = "after_" + action
sys.stdout.write(state[operation])
