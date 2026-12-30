"""The bot's own record that Claude refused its sign-in.

Claude Code ends a turn it could not sign in for with a StopFailure hook, error
``authentication_failed``. usage-limit-hook.sh keeps that in ``<bot_dir>/data/.signed-out``:
the epoch of the first such failure since a turn last succeeded, then when the session it
refused last had started; the file's own time is the newest failure's. The next turn that ends normally removes it. The pane says
nothing a reader can use: it shows an empty prompt, which reads as idle.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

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
    refused a session that started after it was saved, whatever restarted since, and has answered no
    bot on it since, as far as the sessions running now show: a bot that is never started again keeps its record for good. A bot that takes its
    sign-in from another file, or has one nobody can read, says nothing about the computer's.
    ``since`` is the earliest one known; a refusal of the sign-in before this one is not it.

    One gap: a session reads the files a little before data/.spawn is written, so one starting
    while a new sign-in is saved can run on the old one and count against the new."""
    root = Path(root).absolute()
    saved, times = _time(root / ".env"), []
    bots = [Path(bot_dir).absolute() for bot_dir in bot_dirs]

    def on_it(bot_dir):
        return not any(_signs_in(folder, own=folder != root and folder != Path.home()) for folder in _settings(bot_dir))
    refused = [(bot_dir, found) for bot_dir in bots if (found := signed_out(bot_dir)) is not None
               and _began_after(bot_dir, saved) and on_it(bot_dir)]
    answered = max((_time(bot_dir / "data/.last-tool-call") for bot_dir in bots if refused
                    # a settings file saved since it started may have held the sign-in it still runs on
                    and max(saved, *(_time(folder / ".env") for folder in _settings(bot_dir)))
                    < _time(bot_dir / "data/.spawn") < _time(bot_dir / "data/.last-tool-call")
                    and on_it(bot_dir)), default=0)
    for bot_dir, found in refused:
        if _time(bot_dir / "data" / RECORD_NAME) < answered:
            continue
        at = found["since"] and datetime.strptime(found["since"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
        times.append(found["since"] if at and at * 10**9 >= saved else None)
    return {"since": min(filter(None, times), default=None)} if times else None


def _signs_in(folder: Path, *, own: bool) -> bool:
    """Can ``folder``'s ``.env`` decide what a bot signs in with, in place of the computer's saved sign-in? An
    API key can, wherever it is; so can any sign-in line in the bot's or its fleet's (``own``), since an empty one
    there takes the computer's away. True too when nobody can tell. Never returns or keeps a value."""
    from .supervision_inventory import InventoryError, read_bounded_regular

    try:
        text = read_bounded_regular(folder / ".env", 65536)[1].decode("utf-8", "replace")
    except FileNotFoundError:
        return False
    except (InventoryError, OSError):
        return own  # the computer's own was read by saved_signin before anybody asks this
    return bool(_KEY.search(text) or own and _SIGNIN.search(text))


_KEY = re.compile(r"""^\s*(?:export\s+)?ANTHROPIC_(?:API_KEY|AUTH_TOKEN)=(?!\s*$|''\s*$|""\s*$)""", re.M)
_SIGNIN = re.compile(r"^\s*(?:export\s+)?CLAUDE_CODE_OAUTH_TOKEN=", re.M)


def _record(bot_dir: Path) -> list[str]:
    """The record's lines. Raises what a file that is not there, or not a small plain one, raises."""
    from .supervision_inventory import read_bounded_regular

    return read_bounded_regular(bot_dir / "data" / RECORD_NAME, 64)[1].decode("ascii").splitlines()


def _refused_session(bot_dir: Path) -> int:
    """When the session Claude refused last had started; 0 when that is not known. A record without it
    still says so while no session has started since the refusal."""
    from .supervision_inventory import InventoryError

    try:
        lines = _record(bot_dir)
        if len(lines) > 1:
            return int(lines[1])
    except (InventoryError, ValueError, OSError):
        return 0
    started = _time(bot_dir / "data/.spawn")
    return started if started < _time(bot_dir / "data" / RECORD_NAME) else 0


def _began_after(bot_dir: Path, saved: int) -> bool:
    """Whether the session Claude refused last started after a file was ``saved``. False too when its start is not known."""
    return saved < _refused_session(bot_dir)


def refused_session(bot_dir: Path, besides=()) -> tuple[bool, list[Path] | None]:
    """The session Claude refused last, for a reader who knows what the bot's sign-in is now: whether it is the bot's
    newest one, and each file saved since it started that can have given it another sign-in, the newest first: the
    ``.env`` files the bot starts from, and those ``besides``. None for a session whose start is not known. A file that
    was deleted since cannot be seen here."""
    bot_dir = Path(bot_dir).absolute()
    started = _refused_session(bot_dir)
    if not started:
        return False, None
    files = {folder / ".env" for folder in _settings(bot_dir)}.union(besides)
    return started == _time(bot_dir / "data/.spawn"), sorted(
        (path for path in files if not _began_after(bot_dir, _time(path))), key=lambda path: (-_time(path), path))


def signed_out(bot_dir: Path) -> dict | None:
    """None when no record says Claude refuses this bot's sign-in now; else ``since``, in UTC,
    which is None when the record is there and its time cannot be read."""
    from .supervision_inventory import InventoryError

    bot_dir = Path(bot_dir).absolute()
    record = bot_dir / "data" / RECORD_NAME
    refused = _time(record)
    if not refused or _outdated(bot_dir, refused):
        return None
    try:
        since = datetime.fromtimestamp(int(_record(bot_dir)[0]), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except FileNotFoundError:  # a turn succeeded meanwhile
        return None
    except (InventoryError, ValueError, IndexError, OverflowError, OSError):
        since = None
    return {"since": since}
