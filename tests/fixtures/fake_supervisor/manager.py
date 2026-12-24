"""Invoked under the native command's name, in a private directory."""

import json
from pathlib import Path
import sys

root = Path(__file__).parent
argv = [Path(__file__).name, *sys.argv[1:]]
with (root / "trace").open("a") as trace:
    print(json.dumps(argv), file=trace)
state = json.loads((root / "state.json").read_text())
operation = argv[2] if argv[0] == "systemctl" else argv[1]
if state.get("fail") == operation:
    sys.exit(1)
sys.stdout.write(state[operation])
