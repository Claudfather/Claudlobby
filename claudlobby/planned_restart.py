"""A planned restart: an update stopping a bot to bring it back, and what reached it meanwhile.

The update's quiesce writes one marker per running bot in ``<bot_dir>/data/.restarting``
before it stops any of them, and its restore removes the markers once every bot is back.
A marker counts only while ``state/update.json`` still names the same update and that
update has not finished, so one left behind by a crash says nothing.

While a recipient's marker counts, a send that found its session gone is held rather
than failed: the request keeps its UUID and message ID, and the held copy (the sender,
the recipient and the text the recorded message already holds) waits in
``state/held-messages`` until the restore delivers it once, in the order held, through
the ordinary send path. fleet-pulse.sh reads ``started_epoch`` from the marker with sed.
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

from .message_transport import SESSION_ABSENT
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


def _update_running(root: Path, request_id: str) -> bool:
    """The lock-free update record still names this update, unfinished. Unreadable is no."""
    try:
        record = json.loads((Path(root) / "state/update.json").read_bytes())
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict) and record.get("request_id") == request_id
            and record.get("phase") not in (None, "done"))


def active(bot_dir: Path, root: Path, *, now: float | None = None) -> dict | None:
    """The bot's marker, when an update that is still running is restarting it."""
    marker = read_line(marker_path(bot_dir))
    if not marker or marker.get("by") != "update" or not isinstance(marker.get("request_id"), str):
        return None
    started = marker.get("started_epoch")
    if type(started) is not int or not 0 <= (time.time() if now is None else now) - started < MAX_AGE_S:
        return None
    return marker if _update_running(root, marker["request_id"]) else None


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
    carry the message ID, so the view reads which messages wait without opening any."""
    request_id, message_id = record.get("request_id"), record.get("message_id")
    try:
        canonical = str(UUID(request_id)) == request_id
    except (TypeError, ValueError, AttributeError):
        canonical = False
    if not canonical or not isinstance(message_id, str) or not re.fullmatch(ID_PATTERNS["msg"], message_id):
        raise ValueError("held message requires its canonical request UUID and message ID")
    directory = _held_dir(root, create=True)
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


def held_record(route, *, request_id: str, message_id: str, kind: str,
                parent_message_id: str | None, body: str, marker: dict, transmission_event_id: str) -> dict:
    """What redelivery needs. The frozen parties come back from the request itself; the
    text is kept only where the fleet keeps message bodies (the caller checks)."""
    return {"request_id": request_id, "message_id": message_id, "kind": kind, "parent_message_id": parent_message_id, "body": body,
            "transmission_event_id": transmission_event_id,
            "fleet_uid": route.selected_fleet_uid, "selected_fleet": route.selected.fleet.name,
            "sender_fleet": route.origin.fleet.name if route.origin is not None else None,
            "sender_bot": route.origin.bot_id if route.origin is not None else None,
            "human_alias": route.caller.alias if route.origin is None else None,
            "recipient": route.peer.alias, "update_request_id": marker["request_id"],
            "held_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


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
        and prior.transport.status == "failed" and prior.transport.reason == SESSION_ABSENT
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
    """
    from .application_messages import _alert_tiers
    from .message_context import resolve_held_route
    from .message_operations import send_message
    from .message_payload import MessageBody
    from .request_queries import read_request

    resolve = resolve_held_route if resolve is None else resolve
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
                route = resolve(receipt.route, root=Path(root), package=package,
                                selected_fleet=item["selected_fleet"], sender_fleet=item.get("sender_fleet"),
                                sender_bot=item.get("sender_bot"), human_alias=item.get("human_alias"))
                tiers, _ = _alert_tiers(route)
                result = send(route, package, MessageBody.from_input(item["body"]),
                              request_id=item["request_id"], kind=item["kind"],
                              parent_message_id=item.get("parent_message_id"),
                              retry_uncertain=True, require_durable_request=True, _held_attempt=attempt,
                              trusted_tiers=tiers)
                delivered = result.delivery == "submitted"
                if delivered and not result.request_persisted:
                    # A submission without a retained observation is unconfirmed,
                    # whether or not this updater is interrupted before its next save.
                    receipt = read_request(Path(root), item["fleet_uid"], item["request_id"])
                    delivered = _confirmed_retry(receipt, attempt)
        except Exception as exc:  # One held message never stops the others.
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


def restart_reason(record: dict) -> str:
    """What an update record restarts the team for, in the words the lead reads."""
    return "projects change" if (record.get("mission_edit") or {}).get("kind") == "projects" else "update"


def lead_notice(delivered: int, undelivered: int, *, reason: str) -> str:
    """The one plain line the lead reads after the team is back."""
    text = f"Your team restarted for {'the projects change' if reason == 'projects change' else 'an update'} and is back."
    if delivered:
        text += f" {delivered} message{'s' if delivered != 1 else ''} sent during the restart "
        text += "reached their teammates." if delivered != 1 else "reached its teammate."
    if undelivered:
        text += (f" {undelivered} message{'s' if undelivered != 1 else ''} sent during the restart "
                 "could not be confirmed; ask the teammate before sending again.")
    return text + " Carry on with your work."
