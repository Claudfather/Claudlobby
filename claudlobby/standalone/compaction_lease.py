"""Ask the selected host slot whether a compaction holds this exact recipient."""

import importlib.util
import sys


def read(path, fleet, bot) -> str:
    """Keep expiry, boot identity and ownership decisions with the slot's status reader."""
    try:
        spec = importlib.util.spec_from_file_location("compaction_slot", path)
        slot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(slot)
        out = slot.status()[1]
        lease = out.get("lease") or {}
        if out.get("state") != "held" or (lease.get("fleet"), lease.get("bot")) != (fleet, bot):
            return "free"
        left = lease.get("left_s")
        return "held %.1f" % (left if isinstance(left, (int, float)) else 0.0)
    except Exception as exc:
        return "unreadable %s: %s" % (type(exc).__name__, " ".join(str(exc).split())[:200])


if __name__ == "__main__":
    print(read(*sys.argv[1:]))
