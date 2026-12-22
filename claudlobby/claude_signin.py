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


def _time(path: Path) -> int:
    """When the file last changed; 0 for one that is not there or cannot be looked at."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _outdated(bot_dir: Path, refused: int) -> bool:
    """Does something newer than the refusal say it no longer holds?

    A tool call does: Claude answered. So does a session started after a settings file it reads
    was saved, both after the refusal: that session's sign-in has not been refused. A restart
    alone does not, since it starts with the sign-in Claude refused.
    """
    if _time(bot_dir / "data/.last-tool-call") > refused:
        return True
    started = _time(bot_dir / "data/.spawn")
    return started > refused and any(refused < _time(folder / ".env") <= started for folder in _settings(bot_dir))


def _settings(bot_dir: Path) -> set[Path]:
    """The folders whose ``.env`` a bot starts from: lib-common.sh's ``env_tier_rows``."""
    parents = bot_dir.parents  # <fleet>/runtime/bots/<bot>, the fleet under <root>/local/ or the root itself
    return {bot_dir, *parents[2:3], *(folder.parent for folder in parents if folder.name == "local"), Path.home()}


def computer_signed_out(root: Path, bot_dirs) -> dict | None:
    """``signed_out`` for the sign-in saved in the computer's own ``.env``: None unless Claude
    refused a bot that started with it, with nothing saved there since. A bot still on the one before,
    with a sign-in of its own or its fleet's, or with such a file nobody can read, says nothing about
    the computer's. ``since`` is the earliest one known."""
    from .plane.provider_signin import saved_signin

    saved, times = _time(Path(root) / ".env"), []
    for bot_dir in bot_dirs:
        bot_dir = Path(bot_dir).absolute()
        found = signed_out(bot_dir)
        if (found is not None and saved < _time(bot_dir / "data/.spawn") < _time(bot_dir / "data" / RECORD_NAME)
                and all(folder == Path(root).absolute() or saved_signin(folder) == "not_linked"
                        for folder in (bot_dir, bot_dir.parents[2]))):
            times.append(found["since"])
    return {"since": min(filter(None, times), default=None)} if times else None


def signed_out(bot_dir: Path) -> dict | None:
    """None when no record says Claude refuses this bot's sign-in now; else ``since``, in UTC,
    which is None when the record is there and its time cannot be read."""
    from .supervision_inventory import InventoryError, read_bounded_regular

    bot_dir = Path(bot_dir).absolute()
    record = bot_dir / "data" / RECORD_NAME
    refused = _time(record)
    if not refused or _outdated(bot_dir, refused):
        return None
    try:
        text = read_bounded_regular(record, 32)[1].decode("ascii").strip()
        since = datetime.fromtimestamp(int(text), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except FileNotFoundError:  # a turn succeeded meanwhile
        return None
    except (InventoryError, ValueError, OverflowError, OSError):
        since = None
    return {"since": since}
