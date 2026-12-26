"""A running team stopped from the workspace, or its stop taken back.

The computer run's ``run_team`` intent (``host_owner_setup._team_running_run``) does one of these to one
whole team. Each is a command a person can type, carried out by the function behind that command:

- ``stop``: ``fleet stop``. Every bot finishes its step, the lead last.
- ``stop_now``: ``fleet stop --now``. What still runs is cut off.
- ``keep``: ``fleet stop --cancel``. Every stop that still waits is taken back.

A stop shows one card, ``stop_team``, and its yes says whether to let the bots finish their step or to cut
them off (``now``), so one card can offer both. ``keep`` approves nothing, so it has no card. Nothing here
stops a bot itself, writes a stop down or waits for one: ``fleet_stop`` writes the whole team's stop down
before it touches a bot, and the every-minute job goes on with what is on record. So a line that breaks
after that changes nothing. Asking again only reads: it says how the team stands, with no card when nothing
is left to approve.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import time

from ..paths import tmux_socket_for_bot
from ..stop_record import deliberate_stop
from ..stop_request import NOW, StopRequest, on_record
from ..turn_marks import NONE, step, turn_marks
from .owner_access import AccessDenied, AccessUnavailable

STOP, STOP_NOW, KEEP = DO = ("stop", "stop_now", "keep")
#: The card's exact keys, and one bot's on it.
CARD_KEYS = ("bots", "expires_at", "fleet", "now")
BOT_KEYS = ("bot", "lead", "state", "step")


@dataclass(frozen=True)
class _Bot:
    name: str
    folder: Path
    lead: bool
    label: str
    #: ``running``, ``stopping`` or ``stopped``, from this computer's own records
    state: str
    #: its stop on record: a ``StopRequest``, ``UNREADABLE``, or None
    waits: StopRequest | str | None

    @property
    def goes(self):
        """The stop that waits for it and that somebody will carry out."""
        return self.waits if isinstance(self.waits, StopRequest) else None


def _bots(root, package, fleet):
    """How the team's bots stand, in the order they stop: the lead last. A stop on record that cannot be
    read is carried out by nobody, so that bot is ``running``: asking again replaces it."""
    from ..active_config import resolve_active_context
    from ..fleet_operations import _targets
    ctx, bots = resolve_active_context(root=root, fleet=fleet, package=package), []
    for name in _targets(ctx, workers_only=False):
        folder = ctx.paths.bot_runtime(name)
        waits = on_record(root, folder)
        try:
            label = tmux_socket_for_bot(folder)  # the unit's label by construction
        except ValueError:
            label = ""
        down = waits is None and (deliberate_stop(folder, label) or {}).get("state") == "recorded"
        bots.append(_Bot(name, folder, name == ctx.fleet.manager, label, "stopped" if down else
                         "stopping" if isinstance(waits, StopRequest) else "running", waits))
    return bots


def _looked_at(root, fleet, bots):
    """The bots after one look at each one's session, and who is in the middle of a step, both as the
    presence read has it. A stop on record only explains a session that is down, so a bot whose session
    answers is ``running``. The step is ``running``, ``none`` or ``cant_tell``, from the bot's marks and its
    screen. Only a note: it changes all the time."""
    from .sampler import look_once
    panes = {pane["bot"]: pane for pane in look_once(root, [
        {"fleet": fleet, "bot": bot.name, "socket": bot.label} for bot in bots if bot.label])}
    bots = [replace(bot, state="running") if bot.state == "stopped" and panes.get(bot.name, {}).get("status") == "up"
            else bot for bot in bots]
    now = time.time()
    return bots, {bot.name: NONE if bot.state == "stopped" else
                  step(turn_marks(bot.folder), panes.get(bot.name, {}), now) for bot in bots}


def _busy(installation):
    """Whether an update of this computer has not ended: it stops and starts the bots itself."""
    from ..git_update import UpdateError, read_update
    try:
        record = read_update(installation)
    except UpdateError:
        return True
    return record is not None and record["phase"] != "done"


def _said(fleet, rows):
    """A stop's answer: every bot by name, and ``team_stopped`` only when all of them are down."""
    bots = [{"bot": bot, "state": "failed" if state == "unverified" else state, "waits_for": waits_for}
            for bot, state, waits_for in rows]
    return {"state": "team_stopped" if all(row["state"] == "stopped" for row in bots) else "team_stopping",
            "fleet": fleet, "bots": bots}


def plan_running(access, package, fleet, do):
    """The plan of one press: the refusals in the run's order, then the card of a stop. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active) and ``no_team`` (not a team this
    computer runs); for ``keep`` then ``none_waiting``, and it has no card. A stop that has nothing left to
    approve has no card either, but its answer (``said``): every bot is stopped or stopping, and for
    ``stop_now`` none of them still waits for its step. Otherwise ``busy`` while an update has not ended."""
    from ..active_config import runtime_read_stamp
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    if do not in DO:
        raise AccessDenied("invalid_request")
    root, owner = access.root, _owner(access)
    stamp = runtime_read_stamp(root, package=package)  # first: a configuration nobody can read is no "no_team"
    if fleet not in _committed(root, package.installation):
        raise AccessDenied("no_team")
    plan, bots = TeamRun(access, package, fleet, do, owner, stamp), _bots(root, package, fleet)
    if do == KEEP:
        if all(bot.waits is None for bot in bots):
            raise AccessDenied("none_waiting")
        return plan
    bots, steps = _looked_at(root, fleet, bots)
    if all(bot.state == "stopped" or bot.goes and (do == STOP or bot.goes.mode == NOW or bot.goes.begun)
           for bot in bots):
        plan.said = _said(fleet, [(bot.name, bot.state, bot.goes and bot.goes.waits_for) for bot in bots])
        return plan
    if _busy(package.installation):
        raise AccessDenied("busy")
    plan.expires_at = access._now() + PLAN_SECONDS
    plan.card = {"fleet": fleet, "now": do == STOP_NOW, "expires_at": plan.expires_at,
                 "bots": [{"bot": bot.name, "lead": bot.lead, "state": bot.state, "step": steps[bot.name]}
                          for bot in bots]}
    return plan


class TeamRun:
    """One press, as the run carries it out: the card of a stop and what it stood on, or the answer it has already."""

    def __init__(self, access, package, fleet, do, owner, stamp):
        self.access, self.package, self.fleet, self.do = access, package, fleet, do
        self._owner, self._stamp = owner, stamp
        self.card = self.expires_at = self.said = None

    def stands(self):
        """When the yes arrives: ``preview_lapsed`` unless the owner, the workspace binding and the computer's
        committed configuration, so also the team and its bots, are what they were for the card."""
        from ..command_result import CommandFailure
        from .team_answer import _owner
        try:
            if _owner(self.access) != self._owner:
                raise AccessDenied("preview_lapsed")
            self._stamp.check(self.access.root, package=self.package)
        except (AccessDenied, CommandFailure):
            raise AccessDenied("preview_lapsed") from None

    def stop(self, now):
        """Stop the team. ``now`` too writes the whole team's stop down before it touches a bot, so one that is
        cut short leaves nobody running on: the bots it didn't reach finish their step and stop.
        ``not_recorded`` when it could not be written down for every bot: this press then stopped nobody."""
        from ..fleet_operations import FleetLifecycleError
        from ..fleet_stop import record_fleet_stop, stop_fleet
        root, fleet, recorded = self.access.root, self.fleet, False
        try:
            if now:
                record_fleet_stop(root=root, fleet=fleet)
                recorded = True
            rows = stop_fleet(root=root, fleet=fleet, now=now).completed
        except FleetLifecycleError as exc:
            rows = exc.completed  # every bot's own result; none when it ended before the first
        if not rows:
            raise AccessUnavailable("the team's stop is on record") if recorded else AccessDenied("not_recorded")
        return _said(fleet, [(row.bot, row.state, row.waits_for) for row in rows])

    def keep(self):
        """Take back every stop that still waits, and say for each bot what became of it."""
        from ..fleet_operations import FleetLifecycleError
        from ..fleet_stop import cancel_fleet_stop
        try:
            result = cancel_fleet_stop(root=self.access.root, fleet=self.fleet)
        except FleetLifecycleError as exc:
            result = getattr(exc, "cancelled", None)
            if result is None:
                raise AccessUnavailable("the team's stop could not be read") from None
        return {"state": "team_kept", "fleet": self.fleet,
                "bots": [{"bot": bot, "state": outcome, "waits_for": None} for bot, outcome in result.bots]}
