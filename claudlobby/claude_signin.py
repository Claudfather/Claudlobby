"""The bot's own record that Claude refused its sign-in.

Claude Code ends a turn it could not sign in for with a StopFailure hook, error
``authentication_failed``. usage-limit-hook.sh keeps that in ``<bot_dir>/data/.signed-out``:
one line, the epoch of the first such failure since a turn last succeeded; the file's own
time is the newest failure's. The next turn that ends normally removes it. The pane says
nothing a reader can use: it shows an empty prompt, which reads as idle.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

RECORD_NAME = ".signed-out"


def signed_out(bot_dir: Path) -> dict | None:
    """None when Claude has not refused this bot's sign-in; else ``since``, in UTC, which is
    None when the record is there and its time cannot be read."""
    try:
        with open(Path(bot_dir) / "data" / RECORD_NAME, encoding="ascii") as stream:
            text = stream.read(32).strip()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"since": None}
    try:
        since = datetime.fromtimestamp(int(text), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        since = None
    return {"since": since}
