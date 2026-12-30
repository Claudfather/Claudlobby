"""The environment names that say who is calling, in one list per meaning.

A caller carries a name when it is set at all, even to an empty value. The lists
tell callers apart; they are not authentication. `CLAUDLOBBY_ROOT` belongs in
none of them, because the launcher sets it for every command.
`tests/test_caller_markers.py` compares each copy that has to stay elsewhere.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import os

#: A bot's session, and the commands it runs.
BOT_SESSION = ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE")

#: A bot or a timer. `CLAUDLOBBY_TIMER_CONTEXT` is reserved for a timer.
BOT_OR_TIMER = (*BOT_SESSION, "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT")

#: Any bot, timer or fleet setting. Only for a door that takes no fleet from the
#: environment: an operator may name a default fleet in their own shell.
ANY_FLEET_SETTING = (*BOT_OR_TIMER, "FLEET_NAME", "CLAUDLOBBY_FLEET")


def carries(names: Iterable[str], environ: Mapping[str, str] | None = None) -> bool:
    """Whether `environ` (this process's own by default) sets any of `names`."""
    environ = os.environ if environ is None else environ
    return any(name in environ for name in names)
