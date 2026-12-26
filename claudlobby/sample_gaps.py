"""The stretches without a sample, and the updates that ran in them (#2810).

While an update has the bots stopped, the timed job that takes their samples is turned away, so the samples have a gap as long
as the update. This finds the gaps and puts the updates on record beside them. It only reads, and it says what ran in a gap,
never what caused it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .update_history import read_history
from .uptime import _MAX_INTERVAL_SECS, _fmt_duration

_LIMIT = timedelta(seconds=_MAX_INTERVAL_SECS)

MEANING = (
    "gaps are the stretches of more than 10 minutes without a keepalive sample of any bot of the team, or of the one bot asked"
    " for, that reach into the longest window given here, the newest first. to is null while a gap has not ended. updates are"
    " those on record that ran in it, null where none is found and the record of that time is not whole (gaps_unread says what"
    " could not be read). at is when an update switched the version, null when it did not. closed is true for an update that was"
    " closed before it changed anything. That an update ran in a gap does not make it the cause.")


def _told(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_gaps(moments, since: datetime, now: datetime) -> list[dict]:
    """The gaps that ended after ``since``, whole, the newest first. The time before the first sample is none."""
    seen = sorted(one for one in moments if one <= now)
    gaps = [(old, new) for old, new in zip(seen, seen[1:]) if new - old > _LIMIT and new > since]
    if seen and now - seen[-1] > _LIMIT:
        gaps.append((seen[-1], None))
    return [{"from": _told(old), "to": new and _told(new), "seconds": int(((new or now) - old).total_seconds()), "updates": None}
            for old, new in reversed(gaps)]


def _on_record(history) -> list[tuple[str, str, dict]]:
    """Each update with its first and last moment: its own times where the updater kept them. For one from before that both are
    the switch, for a closed one the time it was closed, which its wait for the bots comes before.

    An update can be without an end, because it is at work or stopped half way, and then bots it had started again are sampled.
    So it counts up to its switch, and for 10 minutes from its start: a sample that was being taken can come in just after."""
    rows, timed, before = [], [], history.older
    for one in history.versions:
        if one.by == "update":
            rows.append((one.since, one.since, {"from": before, "to": one.version, "at": one.since, "closed": False}))
        before = None if one.lines_missing else one.version
    for one in history.updates:
        started, ended = one["started"], one["ended"]
        if started is None:
            continue  # it stopped no bot, or when it did is not on record
        row = next((row for row in rows if row[2]["to"] == one["to"] and started <= row[0] <= (ended or row[0])), None)
        if row:
            rows.remove(row)
        else:
            row = (started, started, {"from": one["from"], "to": one["to"], "at": None, "closed": False})
        soon = _told(datetime.fromisoformat(started.replace("Z", "+00:00")) + _LIMIT)
        timed.append((started, ended or max(row[1], soon), row[2]))
    timed += [(one["at"], one["at"], {"from": None, "to": one["version"], "at": None, "closed": True}) for one in history.closed]
    return sorted(rows + timed, key=lambda row: row[0])


def _whole(history, first: str, last: str) -> bool:
    """Whether the record has no hole between the two times. An update that changed only settings is on none from before the
    updater kept its times."""
    return not history.unread and min(one.since for one in history.versions) <= first and not any(
        one.lines_missing and one.since <= last and (one.until is None or one.until >= first) for one in history.versions)


def team_gaps(moments, since: datetime, now: datetime, installation) -> tuple[list[dict], list[str]]:
    """The gaps with their updates, and what could not be read. A record that is lost never takes the gaps away."""
    gaps = find_gaps(moments, since, now)
    if not gaps:
        return [], []
    if installation is None:
        return gaps, ["the updates, because this runs from a checkout and not from an installation"]
    try:
        history = read_history(installation)
    except (OSError, ValueError):
        return gaps, ["Git's log of the installation, which has the updates"]
    updates = _on_record(history)
    for gap in gaps:
        start, end = gap["from"], gap["to"] or _told(now)
        ran = [row for first, last, row in updates if first <= end and last >= start]
        gap["updates"] = ran if ran or _whole(history, start, end) else None
    return gaps, list(history.unread)


def _ran(updates: list[dict] | None) -> str:
    if updates is None:
        return "whether an update ran in it is not known"
    if not updates:
        return "no update on record ran in it"
    said = []
    for one in updates:
        old, new = one["from"] and one["from"][:9], one["to"][:9]
        if one["closed"]:
            said.append(f"to {new}, closed, nothing changed")
        elif one["at"] is None and old == new:
            said.append(f"{new}, no change of version")
        else:
            said.append((f"{old} to {new}" if old else f"to {new}") + ("" if one["at"] else ", the files not switched"))
    return f"{'an update' if len(said) == 1 else f'{len(said)} updates'} ran in it ({'; '.join(said)})"


def gap_lines(gaps: list[dict], unread: list[str], since: datetime, bot: str | None = None) -> tuple[str, ...]:
    """The list as text: the gaps that ended after ``since``. Nothing at all where there is none."""
    shown = [gap for gap in gaps if gap["to"] is None or gap["to"] > _told(since)]
    if not shown:
        return ()
    who = f"{bot} has no sample" if bot else "no bot of the team has a sample"
    lines = [f"Not observed for more than {_MAX_INTERVAL_SECS // 60} minutes, {who}:"]
    for gap in shown:
        when = f"{gap['from']} to {gap['to']}" if gap["to"] else f"since {gap['from']}"
        lines.append(f"  {when}  {_fmt_duration(gap['seconds'])}  {_ran(gap['updates'])}")
    if unread:
        lines.append(f"  Could not be read: {'; '.join(unread)}.")
    return tuple(lines)
