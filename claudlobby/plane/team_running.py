"""A team stopped from the workspace, its stop taken back, or a stopped team started again.

The computer run's ``run_team`` intent (``host_owner_setup._team_running_run``) does one of these to one
whole team. Each is a command a person can type, carried out by the function behind that command:

- ``stop``: ``fleet stop``. Every bot finishes its step, the lead last.
- ``stop_now``: ``fleet stop --now``. What still runs is cut off.
- ``keep``: ``fleet stop --cancel``. Every stop that still waits is taken back.
- ``start``: ``fleet start``. Every bot that is down comes up, the lead last.

A stop shows one card, ``stop_team``, and its yes says whether to let the bots finish their step or to cut
them off (``now``), so one card can offer both. ``keep`` approves nothing, so it has no card. Nothing here
stops a bot itself, writes a stop down or waits for one: ``fleet_stop`` writes the whole team's stop down
before it touches a bot, and the every-minute job goes on with what is on record. So a line that breaks
after that changes nothing. Asking again only reads: it says how the team stands, with no card when nothing
is left to approve.

A start shows one card, ``start_again``, and then runs the command itself in a process of its own: a team
takes minutes, and a page that goes to sleep must not leave half of it down. That process holds a lock until
it ends, however it ends, which is how a later press knows that a start is under way. Another start of that
team then has nothing to approve. A start of another team is refused: one lock guards every start on a
computer, and a bot whose turn finds it taken stays down.
The bots of a team come up together, and one that does not come up holds up none of the others; asking again
starts it. (On a Mac a start takes one bot after the other and ends at the first that does not come up.)

A stop wins over a start that is under way, and its card says that there is one. The yes writes the whole
team's stop down, ends that start as Ctrl-C would and then stops the team as ever. systemd may have the start
of every bot by then, also of those that still wait for their turn: the stop of each cancels it. Without the
end, a bot that is down already could be started right after its stop was carried out, and one that does not
come up could hold everything up for minutes.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import time

from ..paths import tmux_socket_for_bot
from ..stop_record import deliberate_stop
from ..stop_request import NOW, StopRequest, on_record
from ..turn_marks import NONE, step, turn_marks
from .mission_read import with_names
from .owner_access import AccessDenied, AccessUnavailable

STOP, STOP_NOW, KEEP, START = DO = ("stop", "stop_now", "keep", "start")
#: The stop card's exact keys, and one bot's on it. ``starting``: a start of this team is under way, and ends too.
#: Both cards have ``names`` beside them where a person gave some (``mission_read.with_names``).
CARD_KEYS = ("bots", "expires_at", "fleet", "now", "starting")
BOT_KEYS = ("bot", "lead", "state", "step")
#: The start card's, where a bot is also ``down``: no session answers and nobody stopped it.
START_KEYS = ("bots", "expires_at", "fleet")
START_BOT_KEYS = ("bot", "lead", "state")
#: Held by the one start that is under way on this computer; in ``state/``, with that team's name in it and,
#: on a second line, the number of the start's process.
ALIVE = "team-start.alive"
#: How long a stop waits for the start that it ended.
END_SECONDS = 5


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
    #: whether its session answered the look, and its step (``_looked_at``)
    up: bool = False
    step: str = NONE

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
    """The bots after one look at each one's session, as the presence read has it. A stop on record only
    explains a session that is down, so a bot whose session answers is ``running``. The step is ``running``,
    ``none`` or ``cant_tell``, from the bot's marks and its screen. Only a note: it changes all the time."""
    from .sampler import look_once
    panes = {pane["bot"]: pane for pane in look_once(root, [
        {"fleet": fleet, "bot": bot.name, "socket": bot.label} for bot in bots if bot.label])}
    now, seen = time.time(), []
    for bot in bots:
        pane = panes.get(bot.name, {})
        up = pane.get("status") == "up"
        state = "running" if up and bot.state == "stopped" else bot.state
        seen.append(replace(bot, up=up, state=state,
                            step=NONE if state == "stopped" else step(turn_marks(bot.folder), pane, now)))
    return seen


def _halted(bots):
    """The bots that somebody stopped, or whose stop still waits."""
    return {bot.name for bot in bots if bot.state != "running"}


def _busy(installation):
    """Whether an update of this computer has not ended: it stops and starts the bots itself."""
    from ..git_update import UpdateError, read_update
    try:
        record = read_update(installation)
    except UpdateError:
        return True
    return record is not None and record["phase"] != "done"


def _private(root, name, flags):
    """One of a start's two files in ``state/``: this account's own plain file, never a link."""
    fd = os.open(Path(root) / "state" / name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        os.close(fd)
        raise AccessUnavailable("a team start's file is not a private regular file")
    return fd


def _held(fd, how):
    """Whether somebody else holds the lock. A look holds it for a moment too, so one brief second try."""
    for wait in (0.01, None):
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            if wait:
                time.sleep(wait)
    return True


def _whose(fd):
    """The team that the lock's file names, and its start's process: None until that is written down."""
    fleet, _, number = os.pread(fd, 256, 0).decode(errors="replace").partition("\n")
    return fleet, int(number) if number.isdecimal() and int(number) > 1 else None


def _starting(root):
    """The team whose start from the workspace is under way on this computer, or None."""
    try:
        fd = _private(root, ALIVE, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        return _whose(fd)[0] if _held(fd, fcntl.LOCK_SH) else None
    finally:
        os.close(fd)


def _interrupt(number, still):
    """Interrupt this one process if ``still`` says so once there is a handle on it: from then on nobody else is
    meant, even if the number goes to another process. Says whether it was told."""
    try:
        handle = os.pidfd_open(number)
    except AttributeError:  # not on a Mac: there the number is used right after the look
        if told := still():
            os.kill(number, signal.SIGINT)
        return told
    try:
        if told := still():
            signal.pidfd_send_signal(handle, signal.SIGINT)
        return told
    finally:
        os.close(handle)


def _end_start(root, fleet):
    """End this team's start that is under way, as Ctrl-C ends the command in a terminal: it starts no other bot, and
    a native call that runs for one ends before the lock is free (``Adapter._run``; one that is only just being made at
    that moment may outlive it). True once it has ended, by this or by itself. Only the process that holds the lock is
    told: with a handle on it, the lock has to be held and the file has to name it still. One that has just taken the
    lock hasn't cleared an earlier start's number yet, so a number counts at the second look."""
    fd, seen, told = _private(root, ALIVE, os.O_RDONLY), None, False
    until = time.monotonic() + END_SECONDS
    try:
        while _held(fd, fcntl.LOCK_SH):
            whose, number = _whose(fd)
            if whose not in ("", fleet):
                return True  # another team's by now
            if number and number == seen and not told:
                with suppress(OSError):  # it has just ended, or it cannot be told
                    told = _interrupt(number, lambda: _held(fd, fcntl.LOCK_SH) and _whose(fd) == (fleet, number))
            seen = number
            if time.monotonic() >= until:
                return False
            time.sleep(0.05)
        return True
    finally:
        os.close(fd)


@contextmanager
def _hears_ctrl_c():
    """What begins meanwhile hears Ctrl-C, with which ``_end_start`` ends it. A run that a script began in the
    background ignores Ctrl-C, and a program inherits that from the one that begins it, but it inherits no handler:
    so there is one meanwhile, and it does nothing, since the run itself goes on ignoring it."""
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        yield
        return
    signal.signal(signal.SIGINT, lambda *_: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)


def _start_alone(root, installation, fleet):
    """Run ``fleet start`` for this team in a process of its own, as setup's own finish is started
    (``host_owner_setup._start_waiter``): its own session, ``/``, no terminal, what it says in a private log,
    and nothing that would hold the page's line open. One descriptor more, on purpose: the lock ``_starting``
    asks for, in a file that says whose start it is. When another press for this team was faster, its start
    is the one."""
    from ..standalone.installation import _entry_python
    alive = _private(root, ALIVE, os.O_RDWR | os.O_CREAT)
    try:
        if _held(alive, fcntl.LOCK_EX):
            if _starting(root) != fleet:
                raise AccessUnavailable("another team is being started")
            return
        os.ftruncate(alive, 0)
        os.pwrite(alive, f"{fleet}\n".encode(), 0)
        python, _ = _entry_python(installation)
        log = _private(root, f"team-start-{fleet}.log", os.O_WRONLY | os.O_CREAT)
        try:
            os.ftruncate(log, 0)
            with _hears_ctrl_c():
                start = subprocess.Popen([str(python), "-I", "-S", "-B", str(installation.cli), "--root", str(root),
                                          "--fleet", fleet, "fleet", "start"],
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd="/",
                                         start_new_session=True, close_fds=True, pass_fds=(alive,), umask=0o077)
            with suppress(OSError):  # it runs all the same; only a stop cannot end it then, and says so
                os.pwrite(alive, f"{fleet}\n{start.pid}".encode(), 0)
        finally:
            os.close(log)
    finally:
        os.close(alive)


def _said(fleet, rows):
    """A stop's answer: every bot by name, and ``team_stopped`` only when all of them are down."""
    bots = [{"bot": bot, "state": "failed" if state == "unverified" else state, "waits_for": waits_for}
            for bot, state, waits_for in rows]
    return {"state": "team_stopped" if all(row["state"] == "stopped" for row in bots) else "team_stopping",
            "fleet": fleet, "bots": bots}


def plan_running(access, package, fleet, do):
    """The plan of one press: the refusals in the run's order, then the card of a stop. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active) and ``no_team`` (not a team this
    computer runs); for ``keep`` then ``none_waiting``, and it has no card. Where nothing is left to
    approve there is no card either, but the answer (``said``): for a stop when every bot is stopped or stopping, and
    for ``stop_now`` none of them still waits for its step; for a start when that team's is under way or every bot is
    up. While the team is being started a stop always has its card: there is that start to end. Otherwise ``busy`` while an update has not ended, and for a start ``starting`` while another team's is under way."""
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
    halted, starting = _halted(bots), _starting(root)
    if do == START and starting == fleet:
        plan.said = {"state": "team_starting", "fleet": fleet}
        return plan
    bots = _looked_at(root, fleet, bots)
    if do == START:
        if all(bot.up and bot.waits is None for bot in bots):
            plan.said = {"state": "team_running", "fleet": fleet}
            return plan
    elif starting != fleet and all(bot.state == "stopped" or bot.goes and (
            do == STOP or bot.goes.mode == NOW or bot.goes.begun) for bot in bots):
        plan.said = _said(fleet, [(bot.name, bot.state, bot.goes and bot.goes.waits_for) for bot in bots])
        return plan
    if _busy(package.installation):
        raise AccessDenied("busy")
    if do == START and starting is not None:
        raise AccessDenied("starting")
    plan.halted, plan.expires_at = halted, access._now() + PLAN_SECONDS
    plan.card = {"fleet": fleet, "expires_at": plan.expires_at}
    if do == START:
        plan.card["bots"] = [{"bot": bot.name, "lead": bot.lead,
                              "state": "down" if bot.state == "running" and not bot.up else bot.state} for bot in bots]
    else:
        plan.card |= {"now": do == STOP_NOW, "starting": starting == fleet, "bots": [
            {"bot": bot.name, "lead": bot.lead, "state": bot.state, "step": bot.step} for bot in bots]}
    plan.card = with_names(plan.card, root, package.installation, [(fleet, bot.name) for bot in bots])
    return plan


class TeamRun:
    """One press, as the run carries it out: its card and what that stood on, or the answer it has already."""

    def __init__(self, access, package, fleet, do, owner, stamp):
        self.access, self.package, self.fleet, self.do = access, package, fleet, do
        self._owner, self._stamp = owner, stamp
        self.card = self.expires_at = self.said = None
        self.halted = set()

    def stands(self):
        """When the yes arrives: ``preview_lapsed`` unless the owner, the workspace binding and the computer's
        committed configuration, so also the team and its bots, are what they were for the card. A start lapses
        too when somebody stopped a bot that ran, when an update began or when another team is being started: it
        would undo the first and fail at the others. A stop wins over a start that began meanwhile."""
        from ..command_result import CommandFailure
        from .team_answer import _owner
        root = self.access.root
        try:
            if _owner(self.access) != self._owner:
                raise AccessDenied("preview_lapsed")
            self._stamp.check(root, package=self.package)
            if self.do == START and (_starting(root) not in (None, self.fleet) or _busy(self.package.installation)
                                     or _halted(_bots(root, self.package, self.fleet)) - self.halted):
                raise AccessDenied("preview_lapsed")
        except (AccessDenied, CommandFailure):
            raise AccessDenied("preview_lapsed") from None

    def stop(self, now):
        """Stop the team, and first its start if one is under way. ``now`` too writes the whole team's stop down
        before it touches a bot, so one that is cut short leaves nobody running on: the bots it didn't reach finish
        their step and stop. So does a start that does not end at once: it passes over every bot with a later stop
        on record. The team isn't called stopped while it goes on.
        ``not_recorded`` when it could not be written down for every bot: this press then stopped nobody."""
        from ..fleet_operations import FleetLifecycleError
        from ..fleet_stop import record_fleet_stop, stop_fleet
        root, fleet, recorded, ended = self.access.root, self.fleet, False, True
        starting = _starting(root) == fleet
        try:
            if now or starting:
                record_fleet_stop(root=root, fleet=fleet)
                recorded = True
            if starting:
                ended = _end_start(root, fleet)
            rows = stop_fleet(root=root, fleet=fleet, now=now, past_notes=True).completed
        except FleetLifecycleError as exc:
            rows = exc.completed  # every bot's own result; none when it ended before the first
        if not rows:
            raise AccessUnavailable("the team's stop is on record") if recorded else AccessDenied("not_recorded")
        said = _said(fleet, [(row.bot, row.state, row.waits_for) for row in rows])
        return said if ended else {**said, "state": "team_stopping"}

    def start(self):
        """Hand the start to a process of its own. ``not_handed_over`` when that could not be: nothing started."""
        from ..standalone.installation import InstallationError
        try:
            _start_alone(self.access.root, self.package.installation, self.fleet)
        except (OSError, InstallationError, AccessUnavailable):
            raise AccessDenied("not_handed_over") from None
        return {"state": "team_starting", "fleet": self.fleet}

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
