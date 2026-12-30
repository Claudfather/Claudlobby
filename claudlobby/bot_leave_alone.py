"""`bot leave-alone`: set, change or take away the note that nothing restarts or stops a bot for some hours (#4075).

The note is ``leave_alone.py``, which every caller that would restart or stop a bot asks. Who may use the command is
`bot stop`'s own check. The Plane's ``bot_left_alone`` and ``bot_leave_alone_ended`` events are the audit trail, and
the note waits for neither.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import uuid4

from . import leave_alone, planned_restart, stop_request
from .bot_operations import BotLifecycleError, refuse_while_changed
from .bot_stop import _scope
from .fleet_pause import _recorded
from .leave_alone import Note
from .plane.fleet_events import fleet_event_request
from .runtime_admission import (RuntimeIdentity, bound_runtime_release, mutation_admission, runtime_provenance,
                                runtime_release_id)
from .stop_record import read_stop


@dataclass(frozen=True)
class LeaveAloneResult:
    fleet: str
    bot: str
    #: set, ended or none (there was no note, or it was over)
    state: str
    #: the note that stands now, or the one that was taken away
    note: Note | None
    recording: str
    release_id: str | None
    provenance: dict
    session_gone: bool = False

    def data(self) -> dict:
        note = self.note
        return {"fleet": self.fleet, "bot": self.bot, "state": self.state, "by": note and note.by,
                "reason": note and note.reason, "set_at": note and note.since, "until": note and note.end,
                "recording": self.recording, "release_id": self.release_id, **self.provenance}


def leave_bot_alone(*, root: Path, fleet: str | None, bot: str, reason: str,
                    time: str = leave_alone.DEFAULT) -> LeaveAloneResult:
    seconds = leave_alone.seconds(time)
    with _admitted(root, fleet, bot) as (scope, release):
        gone, answered = _session_gone(scope)
        if read_stop(scope.bot_dir) is not None and (gone or not answered):
            raise BotLifecycleError(f"{bot} is stopped, so there is no session to leave alone; "
                                    f"bot start {bot} brings it back")
        if _stop_waits(scope):
            raise BotLifecycleError(f"a stop is on record for {bot}, so it can't be left alone; "
                                    f"bot stop {bot} --cancel takes the stop back")
        if planned_restart.active(scope.bot_dir, scope.root):  # its new session would end the note at once
            raise BotLifecycleError(planned_restart.describe(bot))
        refuse_while_changed(scope.root, "bot leave-alone", scope.fleet, bot)
        note = leave_alone.leave(scope.bot_dir, by=scope.by, reason=reason, seconds=seconds)
        recording = _event("bot_left_alone", scope.root, scope.fleet, bot,
                           {"by": note.by, "reason": note.reason, "until": note.end})
        return LeaveAloneResult(scope.fleet, bot, "set", note, recording, runtime_release_id(release),
                                runtime_provenance(release), session_gone=gone)


def end_leave_alone(*, root: Path, fleet: str | None, bot: str) -> LeaveAloneResult:
    with _admitted(root, fleet, bot) as (scope, release):
        note, recording = take_away(scope.root, scope.fleet, bot, scope.bot_dir, by=scope.by)
        return LeaveAloneResult(scope.fleet, bot, "ended" if note else "none", note, recording,
                                runtime_release_id(release), runtime_provenance(release))


def take_away(root: Path, fleet: str, bot: str, bot_dir: Path, *, by: str) -> tuple[Note | None, str]:
    """End the note and record who did. Returns the one that stood, and whether the record landed."""
    note = leave_alone.end(bot_dir, by=by)
    if note is None:
        return None, "not_requested"
    return note, _event("bot_leave_alone_ended", root, fleet, bot,
                        {"by": by, "set_by": note.by, "reason": note.reason})


@contextmanager
def _admitted(root: Path, fleet: str | None, bot: str):
    with mutation_admission(root, identity=RuntimeIdentity.current(),
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        scope = _scope(root, fleet, bot)
        bound_runtime_release(scope.destination.paths.package, generated=stop_request._is_bot(scope.by))
        yield scope, release


def _stop_waits(scope) -> bool:
    try:
        return stop_request.read_request(scope.root, scope.label) is not None
    except stop_request.StopRequestError:
        return True


def _session_gone(scope) -> tuple[bool, bool]:
    """Is the bot without a session, and did the look get an answer?"""
    from . import status

    unanswered: set[str] = set()
    alive = status._check_tmux_sessions(scope.destination.fleet, scope.destination.paths, [scope.bot], unanswered)
    return not alive and not unanswered, not unanswered


def _event(event: str, root: Path, fleet: str, bot: str, data: dict) -> str:
    from .plane import emit_api

    request_id = str(uuid4())
    return _recorded(emit_api.emit_batch, root, fleet_event_request(
        event, fleet=fleet, subject_kind="actor", subject=f"bot:{fleet}/{bot}", source="lifecycle", key=request_id,
        data={**data, "request_id": request_id}))
