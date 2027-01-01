"""A planned restart: an update stopping a bot to bring it back, and what reached it meanwhile.

The update's quiesce writes one marker per running bot in ``<bot_dir>/data/.restarting``
before it stops any of them, and its restore removes the markers once every bot is back.
A marker counts only while ``state/update.json`` still names the same update and that
update has not finished, so one left behind by a crash says nothing.

While a recipient's marker counts, a send that found its session gone, or that its
compaction refused, is held rather than failed: the request keeps its UUID and message
ID, and the held copy (the sender, the recipient and the text the recorded message
already holds) waits in ``state/held-messages`` until the restore delivers it once, in
the order held, through the ordinary send path. Until then another run of the request
sends nothing and answers ``held`` again. fleet-pulse.sh reads ``started_epoch`` from the
marker with sed.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from uuid import UUID

from .message_transport import COMPACTING, SESSION_ABSENT
from .plane.ids import ID_PATTERNS
from .stop_record import read_line, replace_json, write_line

MARKER = ".restarting"
HELD = "state/held-messages"
# A marker older than this is stale whatever the update record says: no update holds
# its bots that long, and fleet-pulse.sh applies the same bound.
MAX_AGE_S = 3600
HELD_CODE = "held_for_restart"


def marker_path(bot_dir: Path) -> Path:
    return Path(bot_dir) / "data" / MARKER


def write_marker(bot_dir: Path, *, request_id: str, reason: str, now: float | None = None) -> dict:
    epoch = int(time.time() if now is None else now)
    record = {"by": "update", "reason": reason, "request_id": request_id,
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)),
              "started_epoch": epoch}
    write_line(bot_dir, MARKER, record)
    return record


def clear_marker(bot_dir: Path) -> bool:
    try:
        marker_path(bot_dir).unlink()
    except FileNotFoundError:
        return False
    return True


def _running_update(root: Path) -> dict:
    """The lock-free record of an unfinished update; empty when there is none, or it is unreadable."""
    try:
        record = json.loads((Path(root) / "state/update.json").read_bytes())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) and record.get("phase") not in (None, "done") else {}


def active(bot_dir: Path, root: Path, *, now: float | None = None) -> dict | None:
    """The bot's marker, when an update that is still running is restarting it."""
    marker = read_line(marker_path(bot_dir))
    if not marker or marker.get("by") != "update" or not isinstance(marker.get("request_id"), str):
        return None
    started = marker.get("started_epoch")
    if type(started) is not int or not 0 <= (time.time() if now is None else now) - started < MAX_AGE_S:
        return None
    return marker if _running_update(root).get("request_id") == marker["request_id"] else None


def holding(bot_dir: Path, root: Path) -> bool:
    """Has an update taken this bot down, and not brought it back yet? Its own record says
    so, however long it takes. The bot is down, so a stop that waits for it holds up nothing."""
    try:
        return any(
            (row["intent"].get("bot_binding") or [None])[0] == str(bot_dir)
            and (row.get("park") is not None or row.get("stop") is not None) and row.get("restore") != "done"
            for row in _running_update(root).get("consumers", {}).values())
    except (KeyError, TypeError, AttributeError):
        return False


def held_by_update(bot_dir: Path, root: Path) -> bool:
    """Must a stop wait, because the update stops this bot and starts it again itself? Its
    restore then finds the stop on record and leaves the bot down, unless it has asked for its start already."""
    return active(bot_dir, root) is not None or holding(bot_dir, root)


def taking_off(root: Path, fleet: str) -> str | None:
    """The bot that a change which isn't through yet takes off this team, else None. Until then the team stays down: a bot
    that started now could still have the files or the rules of before. None too where the record can't be read, and once the
    change gave up before its first stop (``waited_out``): nothing was changed, whether or not the record is closed yet."""
    record = _running_update(root)
    edit, over = record.get("mission_edit"), record.get("mission_refused") or record.get("waited_out")
    if not isinstance(edit, dict) or over or (edit.get("kind"), edit.get("fleet")) != ("off", fleet):
        return None
    return str(edit.get("bot"))


def describe(bot: str) -> str:
    return f"{bot} is restarting for an update and will be back on its own"


def bot_of(alias: str) -> str:
    """The bot of a ``bot:FLEET/BOT`` alias."""
    return alias.rsplit("/", 1)[-1]


def _held_dir(root: Path, *, create: bool) -> Path:
    path = Path(root) / HELD
    if create:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise OSError("held messages directory is not a private directory this user owns")
    return path


def hold(root: Path, record: dict) -> Path:
    """Keep one held send, atomically and private to this user. Names sort in held order and
    carry the message ID, so the view reads which messages wait without opening any. A message
    has one copy: a new one takes the place of one that an update which failed left behind."""
    request_id, message_id = record.get("request_id"), record.get("message_id")
    try:
        canonical = str(UUID(request_id)) == request_id
    except (TypeError, ValueError, AttributeError):
        canonical = False
    if not canonical or not isinstance(message_id, str) or not re.fullmatch(ID_PATTERNS["msg"], message_id):
        raise ValueError("held message requires its canonical request UUID and message ID")
    directory = _held_dir(root, create=True)
    for left in directory.glob(f"*-{request_id}-{message_id}.json"):
        left.unlink(missing_ok=True)
    name = f"{time.time_ns():020d}-{request_id}-{message_id}.json"
    replace_json(directory, name, record)
    return directory / name


def held(root: Path, *, strict=False) -> list[tuple[Path, dict]]:
    """Held sends in the order they were held; an unreadable one is listed as {}."""
    try:
        directory = _held_dir(root, create=False)
        paths = sorted(path for path in directory.iterdir() if path.name.endswith(".json"))
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    items = []
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except OSError:
            if strict:
                raise
            value = {}
        except (UnicodeError, ValueError):
            value = {}
        items.append((path, value if isinstance(value, dict) else {}))
    return items


def held_message_ids(root: Path) -> set[str]:
    """From the names alone: cheap enough for every conversation read. A copy older than any
    restart (one stranded by a failed update) no longer says its message is waiting."""
    try:
        names = [path.name for path in _held_dir(root, create=False).glob("*.json")]
    except OSError:
        return set()
    oldest = time.time_ns() - MAX_AGE_S * 10**9
    ids = set()
    for name in names:
        parts = name[:-5].split("-", 6)
        if len(parts) == 7 and parts[0].isdigit() and int(parts[0]) >= oldest:
            ids.add(parts[-1])
    return ids


def message_copy(route, *, request_id: str, message_id: str, kind: str, parent_message_id: str | None, body: str,
                 assignment_id: str | None = None, notes: str | None = None) -> dict:
    """What redelivery needs. The frozen parties come back from the request itself; the
    text is kept only where the fleet keeps message bodies (the caller checks).
    ``assignment_id`` names the assignment whose instructions these are, ``notes`` the words that were searched for
    vault notes to go with them."""
    return {"request_id": request_id, "message_id": message_id, "kind": kind, "parent_message_id": parent_message_id, "body": body,
            "fleet_uid": route.selected_fleet_uid, "selected_fleet": route.selected.fleet.name,
            "sender_fleet": route.origin.fleet.name if route.origin is not None else None,
            "sender_bot": route.origin.bot_id if route.origin is not None else None,
            "human_alias": route.caller.alias if route.origin is None else None,
            "recipient": route.peer.alias, "held_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **({} if assignment_id is None else {"assignment_id": assignment_id}),
            **({} if notes is None else {"notes": notes})}


def held_record(route, *, marker: dict, transmission_event_id: str, **message) -> dict:
    """The copy of a message held for the update that restarts its recipient."""
    return {**message_copy(route, **message), "update_request_id": marker["request_id"],
            "transmission_event_id": transmission_event_id}


def route_again(root: Path, package, item: dict, *, resolve=None, receipt=None):
    """The route that a kept message's request froze, resolved again. Raises when the request is another's."""
    from .message_context import resolve_held_route
    from .request_queries import read_request

    if receipt is None:
        receipt = read_request(Path(root), item["fleet_uid"], item["request_id"])
    if receipt.message_id != item["message_id"] or receipt.route is None:
        raise ValueError("held message differs from its request")
    return (resolve or resolve_held_route)(
        receipt.route, root=Path(root), package=package, selected_fleet=item["selected_fleet"],
        sender_fleet=item.get("sender_fleet"), sender_bot=item.get("sender_bot"), human_alias=item.get("human_alias"),
        operation=receipt.operation)


def remove_consumed(root: Path, consumed: dict) -> None:
    """Only remove entries observed again in the private queue, never paths from a record."""
    from .git_update import _sync
    directory = _held_dir(root, create=False)
    for path in sorted(directory.iterdir()):
        if path.name.endswith(".json") and path.name in consumed:
            path.unlink(missing_ok=True)
    _sync(directory)


def _confirmed_retry(receipt, attempt):
    """Only an observed submission immediately after the held absence confirms delivery."""
    return any(
        prior.transmission_event_id == attempt and prior.transport is not None
        and prior.transport.status == "failed" and prior.transport.reason in (SESSION_ABSENT, COMPACTING)
        and retry.transport is not None and retry.transport.status == "submitted"
        for prior, retry in zip(receipt.transmissions, receipt.transmissions[1:]))


def deliver_held(root: Path, package, consumed=None, checkpoint=None, *, resolve=None, send=None) -> dict[str, dict[str, list[str]]]:
    """Send every held message once, in the order held.

    Each goes through the ordinary send path under its original request UUID as an
    explicit retry of the attempt its recipient's absence failed, so the recipient sees
    it once. One that cannot go is reported, never tried again: a second try could not
    tell an uncertain first one apart. Returns the fleets' delivered and undelivered
    recipients, keyed by selected fleet. An updater supplies a consumed mapping so
    it can save the outcomes and notice counts before removing the queue entries.
    A busy request pauses the drain before a delivery attempt, preserving order.
    """
    from .application_messages import _alert_tiers
    from .git_update import UpdateError
    from .message_operations import send_message
    from .message_payload import MessageBody
    from .request_queries import read_request
    from .request_receipts import ReceiptBusy, locked_request

    send = send_message if send is None else send
    report: dict[str, dict[str, list[str]]] = {}
    for path, item in held(root, strict=consumed is not None):
        fleet = item.get("selected_fleet") or "unknown"
        outcome = report.setdefault(fleet, {"delivered": [], "undelivered": []})
        recipient = bot_of(str(item.get("recipient", ""))) or "a teammate"
        if consumed is not None and path.name in consumed:
            outcome[consumed[path.name]].append(recipient)
            continue
        delivered = False
        try:
            # Classify a previous retry and reserve a new attempt under one lock.
            # An explicit retry may still be recording its transport outcome.
            with locked_request(root, item["fleet_uid"], item["request_id"]) as store:
                receipt = read_request(Path(root), item["fleet_uid"], item["request_id"])
                if receipt.message_id != item["message_id"] or receipt.route is None or not receipt.transmissions:
                    raise ValueError("held message differs from its request")
                # Older updaters did not retain the attempt ID. Only their original
                # attempt is safe to retry, never an intervening retry of that request.
                attempt = item.get("transmission_event_id", receipt.transmissions[0].transmission_event_id)
                if not isinstance(attempt, str) or not attempt:
                    raise ValueError("held message has no original attempt")
                if receipt.transmissions[-1].transmission_event_id != attempt:
                    delivered = _confirmed_retry(receipt, attempt)
                else:
                    route = route_again(root, package, item, resolve=resolve, receipt=receipt)
                    tiers, _ = _alert_tiers(route)
                    result = send(route, package, MessageBody.from_input(item["body"]),
                                  request_id=item["request_id"], kind=item["kind"],
                                  parent_message_id=item.get("parent_message_id"),
                                  retry_uncertain=True, require_durable_request=True,
                                  _held_attempt=(attempt, path, item, store),
                                  trusted_tiers=tiers)
                    delivered = result.delivery == "submitted"
                    if delivered and not result.request_persisted:
                        # A submission without a retained observation is unconfirmed,
                        # whether or not this updater is interrupted before its next save.
                        receipt = read_request(Path(root), item["fleet_uid"], item["request_id"])
                        delivered = _confirmed_retry(receipt, attempt)
        except ReceiptBusy as exc:
            # The sender may still be committing or withdrawing this hold.
            raise UpdateError("held message request is busy, continue the same update") from exc
        except Exception as exc:
            print(f"held-messages: one held message was not delivered ({type(exc).__name__})",
                  file=sys.stderr, flush=True)
        status = "delivered" if delivered else "undelivered"
        outcome[status].append(recipient)
        if consumed is None:
            path.unlink(missing_ok=True)
        else:
            consumed[path.name] = status
            if checkpoint is not None:
                # A failed reservation can leave no new receipt. Save its outcome
                # before the next item, or continuation could send out of order.
                checkpoint()
    return report


#: Each change of a team by its kind, as ``(reason, at the start of a sentence, inside one)``. A lead of another team on
#: the computer reads it too.
_CHANGES = {"projects": ("projects change", "A projects change", "the projects change"),
            "settings": ("team change", "A change of a team", "a change of a team"),
            "off": ("bot change", "A change of a team's bots", "a change of a team's bots"),
            "lead": ("lead change", "A change of who runs a team", "a change of who runs a team")}
_SAID = {reason: words for reason, *words in _CHANGES.values()}


def restart_reason(record: dict) -> str:
    """What an update record restarts the team for, in the words the lead reads."""
    return _CHANGES.get((record.get("mission_edit") or {}).get("kind"), ("update",))[0]


def _some(bots, lead) -> str:
    """These bots of a team as its lead reads them, itself first."""
    others = [bot for bot in bots if bot != lead]
    named = ["you", *others] if lead in bots else others
    return f"{', '.join(named[:-1])} and {named[-1]}" if len(named) > 1 else named[0]


def lead_warning(*, reason: str, off: bool = False, bots=None, lead: str = "") -> str:
    """What each team's lead reads before the restart, and what it reads when that does not come after all. `bots`: the
    names of those that restart, when the others of the team keep running; None for the whole team."""
    if off:
        return (f"The {reason} did not start, and nothing was restarted. Carry on with your work, and tell the bots "
                "that you asked to stop.")
    what = _SAID.get(reason, ("An update",))[0]
    if bots is None:
        return (f"{what} is about to restart your team. "
                "Finish the step you are in, commit, start nothing new, and tell your busy bots.")
    others = [bot for bot in bots if bot != lead]
    text = f"{what} is about to restart {_some(bots, lead)}. The rest of your team keeps running."
    if lead in bots:
        text += " Finish the step you are in, commit and start nothing new."
    if others:
        text += (f" Give {_some(others, lead)} no new work until {'it is' if len(others) == 1 else 'they are'} back, and "
                 "tell a busy one to finish its step and commit.")
    return text


def called(team, bot: str) -> str:
    """A bot of ``team`` as another one reads it: by the name that people typed, with the short one that commands take, or by
    the short one alone where that says the same."""
    from .composer import _plain_name
    shown = _plain_name(team.bots[bot].display_name)
    return f"{shown} ({bot})" if shown and shown.casefold() != bot.casefold() else bot


def _ask_it_first(was: str) -> str:
    """The record of a task has what was last reported, and the person may have answered since."""
    return (f" Before you ask your person about a task that {was} has, read what {was} reports or ask {was}: the record can be "
            "older than the work.")


def new_lead(was: str, work: dict | None, shown: str | None = None) -> str:
    """What the bot reads that runs its team from now on, before the line about the restart. ``work`` is how much is open
    (``lead_edit.open_work``), None when that can't be told. ``shown`` is ``was`` as ``called`` has it."""
    text = f"You run this team now. Before that it was {shown or was}."
    if work is None:
        return text
    with_whom = [f"{work[key]} with {name}" for key, name in (("was", was), ("lead", "you")) if work[key]]
    text += f" Open tasks: {work['all']}" + (f", of them {' and '.join(with_whom)}." if with_whom else ".")
    if with_whom:
        text += " Hand on what you can't finish."
    return text + (_ask_it_first(was) if work["was"] else "")


def _send_to(lead: str) -> str:
    """A lead takes work from the person alone, so a request that another bot passes on to it would lie there."""
    return (f" If your person asks you for new work, a review or an approval, tell them at once that {lead} runs the team now "
            f"and is the one to ask. Don't pass the request on: {lead} can't take it from you.")


def led_until_now(lead: str, shown: str | None = None) -> str:
    """What the bot reads that ran the team until now. A request of its own that is open now can't be used any more.
    ``shown`` is ``lead`` as ``called`` has it. It never begins the line: typed into a window, a name could be a command."""
    return (f"From now on {shown or lead} runs this team. Hand it what you can't finish. If you asked for an approval as the "
            f"lead and didn't use it, {lead} has to ask for it anew.{_send_to(lead)}")


def first_lead(was: str, work: dict | None, shown: str | None = None) -> str:
    """``new_lead`` for one that joined a bot which worked alone until now. That one keeps its tasks, and only the lead can
    close them."""
    text = f"You run this team now. Until now {shown or was} worked alone."
    if work is None:
        return text
    if not work["was"]:
        return f"{text} Open tasks: {work['all']}."
    return (f"{text} Open tasks: {work['all']}, of them {work['was']} with {was}, which goes on with "
            f"{'it' if work['was'] == 1 else 'them'} and reports to you. You close them.{_ask_it_first(was)}")


def worked_alone(lead: str, shown: str | None = None) -> str:
    """What the bot reads that worked alone until now. No name begins the line, as in ``led_until_now``."""
    return (f"From now on {shown or lead} runs this team and gives you your work. Go on with the tasks that you have, and report "
            f"to {lead}, who closes them. If you were given an approval to put a change into the project, or for a task that isn't yours, "
            f"and didn't use it, {lead} has to ask for it anew.{_send_to(lead)}")


def lead_notice(delivered: int, undelivered: int, *, reason: str, down: str = "", bots=None, lead: str = "") -> str:
    """The one plain line the lead reads after the restart. `down` names the team's bots that are not back, and `bots`
    those that restarted, when the others kept running: none for a team that only sent somebody a message meanwhile, and
    None for the whole team."""
    who = "Your team" if bots is None else _some(bots, lead) if bots else ""
    text = f"{who[0].upper()}{who[1:]} restarted for {_SAID.get(reason, ('', 'an update'))[1]}" if who else ""
    if down:
        text += (f"{'. ' if who else ''}{down} The rest of the team is {'back' if bots is None else 'running'}. "
                 "The operator puts that right, then runs: claudlobby host update continue.")
    elif who:
        text += f" and {'is' if bots is None or len(bots) == 1 and lead not in bots else 'are'} back."
    if delivered:
        text += f" {delivered} message{'s' if delivered != 1 else ''} sent during the restart "
        text += "reached their teammates." if delivered != 1 else "reached its teammate."
    if undelivered:
        text += (f" {undelivered} message{'s' if undelivered != 1 else ''} sent during the restart "
                 "could not be confirmed; ask the teammate before sending again.")
    return f"{text} Carry on with your work.".lstrip()
