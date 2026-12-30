"""BOTS, the part of a manager's brief that says how each bot of the team stands (#1361, #2206).

Every fact is ``collect_fleet_status``'s, the function behind `fleet status`: for the same moment both say the same.
Here is only the order, those that need a person first, and the words. What could not be read is `unknown`
with its reason, never an empty place: ``unreadable`` names it in the row, ``degraded`` its source.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone

from . import leave_alone
from .plain_words import visible
from .status import SESSION_SILENT, BotStatus, left_alone_facts, screen_facts, short_count, stopping_facts
from .stop_request import UNREADABLE, stopping_when
from .uptime import _fmt_duration

#: The groups in the order of the section.
GROUPS = ("needs_a_person", "unknown", "waiting", "idle_with_work", "idle", "working", "away")
_ISSUE = "#1361"
_NO_PLANE = "the plane could not be read"
_GONE = "its session is gone"
#: How many bots with a note the short brief at a start names.
_NAMED_AT_START = 3
#: How many characters of a reason a line shows; ``--json`` has it whole.
_REASON_WIDTH = 60
#: Reasons of a bot that has not worked yet. Its context is not known, and that is no fault of a source.
_NOTHING_THERE = ("no_transcript", "no_main_usage_row_in_transcript", "transcript_directory_missing_or_untrusted")
#: What the window of a bot waits on where `fleet status` says `unknown`, by its newest heartbeat.
_WINDOW_WAITS = {"HELD": "a text in its input box was never sent", "LIMIT": "its usage limit is reached"}


def _group(bs: BotStatus) -> str:
    if bs.turn or bs.at_a_menu or bs.state in {"down", "signed_out", "first_use"}:
        return "needs_a_person"
    if bs.stopping == UNREADABLE or bs.stopping_nobody_looks:  # neither can be counted on to end by itself
        return "needs_a_person"
    if bs.state in {"stopped", "restarting"}:
        return "away"
    if bs.state == "blocked" or _waits_at_its_window(bs):
        return "waiting"
    if bs.state == "working":
        return "working"
    if bs.state != "idle" or bs.open_assignments is None:
        return "unknown"
    return "idle_with_work" if bs.open_assignments else "idle"


def _waits_at_its_window(bs: BotStatus) -> bool:
    return bs.state == "unknown" and bs.tmux_alive and bs.pane_state in _WINDOW_WAITS


def _since(bs: BotStatus, now: datetime) -> datetime | None:
    """Since when it stands as it does, None where nobody recorded that."""
    if bs.at_a_menu:
        said = bs.screen.menu_since
    elif bs.turn and bs.turn["since"]:
        said = bs.turn["since"]
    elif bs.state == "working":
        return None if bs.busy_age_secs is None else now - timedelta(seconds=bs.busy_age_secs)
    elif bs.state in {"idle", "blocked"}:
        return bs.idle_since
    elif bs.state in {"down", "stale"}:
        return bs.last_heartbeat
    else:
        said = {"signed_out": bs.signed_out_since, "stopped": bs.stopped_since,
                "restarting": bs.restarting_since}.get(bs.state)
    try:
        found = datetime.fromisoformat(said.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def _why_unknown(bs: BotStatus, now: datetime) -> str | None:
    """Why `fleet status` can't say how the bot stands, None where it can."""
    if bs.session_undetermined:
        return SESSION_SILENT
    if bs.state not in {"unknown", "stale"} or bs.at_a_menu or _waits_at_its_window(bs):
        return None
    if bs.plane_unreachable:
        return _NO_PLANE if bs.tmux_alive else f"{_GONE} and {_NO_PLANE}"
    if not bs.tmux_alive:
        return f"{_GONE} and nobody can tell whether it was stopped on purpose"
    if bs.last_heartbeat is None:
        return "no heartbeat on record"
    if bs.state == "stale":
        return f"no heartbeat for {_fmt_duration((now - bs.last_heartbeat).total_seconds())}"
    return "its heartbeat could not tell what it does"


def _row(bs: BotStatus, now: datetime) -> dict:
    since, context, first = _since(bs, now), bs.context or {}, next(iter(bs.work_assignments), None)
    unread = {"state": _why_unknown(bs, now),
              "open": None if bs.open_assignments is not None else
              _NO_PLANE if bs.plane_unreachable and bs.work_unavailable == bs.plane_unreachable else
              bs.work_unavailable or "not read",
              "context_tokens": None if context.get("tokens") is not None else context.get("reason") or "not read"}
    return {
        "bot": bs.name, "group": _group(bs), "state": bs.state, "pane_state": bs.pane_state or None, "turn": bs.turn,
        "since": since and since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seconds": None if since is None else max(0, int((now - since).total_seconds())),
        "open": bs.open_assignments,
        "task": {"task_id": first.task_id, "title": first.title} if first and bs.open_assignments else None,
        "context_tokens": context.get("tokens"),
        **screen_facts(bs), **stopping_facts(bs), **left_alone_facts(bs),
        "unreadable": {field: why for field, why in unread.items() if why}}


def bot_rows(statuses: list[BotStatus], viewer: str, now: datetime) -> list[dict]:
    """One row for each bot in the order of ``GROUPS``, inside a group in the team's own, the viewer's last."""
    rows = [_row(bs, now) for bs in statuses]
    return sorted(rows, key=lambda row: (GROUPS.index(row["group"]), row["bot"] == viewer))


def bots_section(fleet, paths, viewer: str, degraded: list, *, tasks=None) -> dict:
    """``{"observed_at", "items"}``, or ``{}`` when the team could not be read at all. ``tasks`` are the ones the
    brief has read already."""
    from .brief import Degradation
    from .status import collect_fleet_status

    try:
        statuses = collect_fleet_status(fleet, paths, tasks=tasks, processes=False)
    except Exception as exc:  # noqa: BLE001 - named in the brief, whose other sections stand
        degraded.append(Degradation(field="bots", mode="omitted", issue=_ISSUE,
                                    reason=f"how the team stands could not be read: {exc or type(exc).__name__}"))
        return {}
    now = datetime.now(timezone.utc)
    for source, reason_of in (
            ("session", lambda bs: SESSION_SILENT if bs.session_undetermined else ""),
            ("heartbeats", lambda bs: bs.plane_unreachable),
            ("work", lambda bs: bs.work_unavailable),
            ("context", lambda bs: "" if (reason := (bs.context or {}).get("reason")) in _NOTHING_THERE else reason)):
        named: dict[str, list[str]] = {}
        for bs in statuses:
            if reason := reason_of(bs):
                named.setdefault(reason, []).append(bs.name)
        if named:
            degraded.append(Degradation(
                field=f"bots.{source}", mode="labeled", issue=_ISSUE, count=sum(map(len, named.values())),
                reason="; ".join(f"{reason}: {', '.join(bots)}" for reason, bots in named.items())))
    return {"observed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "items": bot_rows(statuses, viewer, now)}


# --- the text --------------------------------------------------------------------------


def _reason(text: str) -> str:
    from .task_recheck import _clip
    return _clip(visible(text), _REASON_WIDTH)


def _kind(row: dict) -> str:
    """The words the first line counts a bot under."""
    turn = (row["turn"] or {}).get("state")
    return {"down": "down", "signed_out": "signed out of Claude", "first_use": "at Claude's first-use screens",
            "stopped": "stopped on purpose", "restarting": "restarting for an update"}.get(row["state"]) or (
        "at a menu or a question" if row["menu"] else None) or {
        "quiet": "quiet in the middle of a turn", "failed": "after a failed turn"}.get(turn) or (
        "with a stop that can't be read" if row["stopping"] == UNREADABLE else
        "with a stop that nothing is finishing" if row["stopping_nobody_looks"] else None) or {
        # A turn was open, the session is gone and nobody can say why: it needs a look and counts as unknown.
        "needs_a_person": "unknown", "idle_with_work": "idle with open work"}.get(row["group"], row["group"])


def _behind_the_menu(row: dict) -> str | None:
    """What else is known of a bot at a menu, None where it is nothing. No time: the line's time is the menu's."""
    turn = row["turn"] or {}
    if turn.get("state") == "quiet":
        return "in the middle of a turn"
    if turn.get("state") == "failed":
        return f"its last turn ended on an error ({_reason(turn['error'])})"
    if row["state"] == "blocked":
        return "its tasks are blocked" if (row["open"] or 0) > 1 else "its task is blocked"
    return _WINDOW_WAITS.get(row["pane_state"]) if row["state"] == "unknown" else None


def _stands(row: dict) -> str:
    """How one bot stands, in words."""
    turn, seconds = row["turn"] or {}, row["seconds"]
    ago = None if seconds is None else _fmt_duration(seconds)
    state = row["state"]
    if state == "down":
        return ((f"down, last seen {ago} ago" if ago else "down, no heartbeat on record")
                + (" in the middle of a turn" if turn else ""))
    if state == "signed_out":
        return "signed out of Claude" + (f" for {ago}" if ago else "")
    if state == "first_use":
        return "at one of Claude's first-use screens"
    if row["menu"]:
        return "; ".join(filter(None, (f"at a menu or a question on its screen, seen for {ago}", _behind_the_menu(row))))
    if turn.get("state") == "quiet":
        return f"in the middle of a turn, no tool call for {ago}"
    if turn.get("state") == "failed":
        return f"its last turn ended on an error ({_reason(turn['error'])}) {ago} ago"
    if state == "stopped":
        return "stopped on purpose" + (f" {ago} ago" if ago else "")
    if state == "restarting":
        return "restarting for an update" + (f" since {row['since'][11:16]} UTC" if ago else "")
    if state == "blocked":
        return " ".join(filter(None, ("waiting", ago))) + (
            ", its tasks are blocked" if (row["open"] or 0) > 1 else ", its task is blocked")
    if row["group"] == "waiting":
        return f"waiting, {_WINDOW_WAITS[row['pane_state']]}"
    if why := row["unreadable"].get("state"):
        return f"unknown, {why}" + (", in the middle of a turn" if turn else "")
    said = " ".join(filter(None, (state, ago)))
    if state == "idle":
        said += {"idle_with_work": " with open work", "idle": ", nothing open"}.get(row["group"], "")
        return said if ago else f"{said}, since when is unknown"
    return said


def _stop(row: dict) -> str:
    """The stop on record for it, in the words of ``stop_request``."""
    if row["stopping"] == UNREADABLE:
        return "a stop is on record but can't be read, and new messages to it are refused"
    said = stopping_when(now=row["stopping_now"], waits_for=row["stopping_waits_for"], begun=row["stopping_begun"])
    return said + (", but nothing on this computer is finishing this stop" if row["stopping_nobody_looks"] else "")


def _left_alone(row: dict) -> str:
    """The note to leave it alone, in the words of ``fleet status``."""
    gone = row["state"] == "down" or (row["unreadable"].get("state") or "").startswith(_GONE)
    note = {key: row["left_alone"][key] for key in ("until", "by", "reason")}
    return leave_alone.said(**note, gone=gone).removesuffix(".")  # the line goes on


def _line(row: dict, width: int) -> str:
    from .brief import _row_text

    unread, said = row["unreadable"], [_stands(row)]
    if row["left_alone"]:
        said.append(_left_alone(row))
    if row["stopping"]:
        said.append(_stop(row))
    if row["open"] is None:
        said.append(f"open work unknown ({_reason(unread['open'])})")
    elif row["open"]:
        said.append(f"{row['open']} open: {_row_text(row['task'] and row['task']['title'])}")
    elif row["group"] != "idle":
        said.append("nothing open")
    said.append(f"context unknown ({_reason(unread['context_tokens'])})" if row["context_tokens"] is None
                else f"context {short_count(row['context_tokens'])}")
    return f"  {row['bot']:<{width}}  {'; '.join(said)}"


def bot_lines(section: dict, limit: int, mark: str = "") -> list[str]:
    """The section as text: every bot counted, and the first ``limit`` with a line each."""
    if not section:
        return [f"BOTS{mark}", "  (unavailable — see DEGRADED)"]
    rows = section["items"]
    counts = ", ".join(f"{number} {kind}" for kind, number in Counter(map(_kind, rows)).items())
    if alone := [row["bot"] for row in rows if row["left_alone"]]:
        counts += f"; left alone: {', '.join(alone)}"  # all of them, also those whose line is cut
    shown = rows[:limit]
    width = max(len(row["bot"]) for row in shown)
    lines = [f"BOTS ({len(rows)}): {counts}{mark}", *(_line(row, width) for row in shown)]
    if len(rows) > len(shown):
        lines.append(f"    ... showing {len(shown)} of {len(rows)}, those that need a person first "
                     "— full list in --json")
    return lines


# --- the short brief at a start ---------------------------------------------------------


def left_alone_at_start(fleet, paths, viewer: str, now: int) -> str | None:
    """The one line of a manager's short brief: which bots of its team have a note to leave them alone, and until
    when. None for anybody else and without a note. It costs a look at one small file for each bot."""
    from .brief import _manages_fleet

    if not _manages_fleet(fleet, viewer):
        return None
    notes = [(bot, note) for bot in fleet.bots if (note := leave_alone.standing(paths.bot_runtime(bot), now=now))]
    if not notes:
        return None
    today, said = datetime.fromtimestamp(now, timezone.utc).date(), []
    for bot, note in notes[:_NAMED_AT_START]:
        end = datetime.fromtimestamp(note.until, timezone.utc)
        said.append(f"{bot} until {end:{'%H:%M' if end.date() == today else '%Y-%m-%d %H:%M'}} UTC"
                    + (" (its note can't be read)" if note.by is None else ""))
    if more := len(notes) - len(said):
        said.append(f"+{more} more")
    return f"left alone: {', '.join(said)}"
