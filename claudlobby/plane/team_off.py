"""A bot leaves its team, from the workspace: one card, one change.

The computer run's off intent (``host_owner_setup._off_run``) takes one bot off a team whose bots are all stopped, on the card
``take_off``. The change itself is the reviewed updater's (``off_edit``). The team stays stopped, and no bot of it can be started
until the change is through (``planned_restart.taking_off``). A bot of another team restarts only where its files change with it.

- ``plan_off`` refuses before any card, writing nothing, and makes the card.
- ``TakeOff.apply`` hands the reviewed change to the updater and does not wait for it; the overview read tells where it stands
  (``mission_read``).
- ``take_back`` is the change's last step on the computer: what the owner approved for the bot and nobody used is taken back, in
  the owner's name, as a part of the same yes. It can take back, and nothing else.

A request of the bot that waits for an answer refuses the change (``request_waits``). Work that it has stays open, for the bot
that runs the team to hand out again.

The card is made from the team's finished file and the finished permissions, never from what was asked. Its yes is the only
authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager
import os
import time
from uuid import uuid4

from .mission_read import with_names
from .owner_access import AccessDenied
from .team_lead import AGAIN_LIMIT, RequestWaits, _who, requests, unused
from .team_projects import READ_SECONDS, CardChange, _waiting, bounded_title, restarting

#: The card's action, and its exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
ACTION = "take_off"
CARD_KEYS = ("bot", "bots", "expires_at", "fleet", "keys", "lead", "nobody_changes", "nobody_checks", "open", "others",
             "projects", "request_id", "taken_back", "taken_back_more", "takes_back")
#: Why the approvals are taken back, as the records keep it.
REASON = "The bot was taken off its team."


def _work(access, package, fleet, bot):
    """``(open, approved)``: how many open tasks this bot has, and ``{request: (task title, digest of what it covers)}`` of
    what the owner approved for it and nobody used. ``RequestWaits`` for one of its requests that waits for an answer,
    ``unreadable`` when they can't all be read in time."""
    from ..task_state import read_tasks
    from .team_answer import _snapshot
    try:
        host_uid, fleet_uid, uids = _who(access, package, fleet)
        approved = {}
        with _snapshot(access.root, host_uid) as conn:
            for task, item in requests(conn, access, host_uid, fleet_uid, time.monotonic() + READ_SECONDS):
                # A history that doesn't add up allows nothing, whoever is on the team.
                if item["state"] == "unavailable" or item["requester"]["uid"] != uids[bot]:
                    continue
                if item["state"] == "pending" and item["open"]:
                    raise RequestWaits(task.title)
                if item["state"] == "approved" and unused(conn, host_uid, fleet_uid, item["permission_id"]):
                    approved[item["permission_id"]] = bounded_title(task.title), item["scope_sha256"]
            having = [task for task in read_tasks(conn, fleet_uid=fleet_uid).tasks
                      if task.open and task.current_assignment and task.current_assignment.assignee_uid == uids[bot]]
        return len(having), approved
    except AccessDenied:
        raise
    except Exception:
        raise AccessDenied("unreadable") from None


def _stopped(access, package, fleet):
    """``team_runs`` or ``still_stopping`` unless somebody stopped every bot of the team and none has a session."""
    from . import team_running
    bots = team_running._looked_at(access.root, fleet, team_running._bots(access.root, package, fleet))
    if any(bot.state == "running" for bot in bots):
        raise AccessDenied("team_runs")
    if any(bot.up or bot.state != "stopped" for bot in bots):
        raise AccessDenied("still_stopping")


def _in_whose_name(access, package, fleet):
    """The owner's name in this team's records, else None. Looked up before the card, so that the change's last step can't
    find out that there is none."""
    from .team_answer import _aliases, _context
    alias = (_aliases(access, package.installation)[0] or {}).get(fleet)
    if alias is not None:
        try:
            _context(access.root, package, fleet, alias)
        except AccessDenied:
            return None
    return alias


def plan_off(access, package, fleet, bot):
    """The plan of a team without one of its bots: the refusals, in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``; then the reviewed updater's own (``off_edit``): ``team_file_edited``, ``no_bot``,
    ``one_bot``, ``made_another_way``, ``two_bots``, ``runs_team``, ``telegram``, ``team_file_differs``
    (``team_bot.TeamFileDiffers``), ``permissions``, ``not_editable``, ``needs_update``; then ``team_runs``,
    ``still_stopping``, ``request_waits`` (``RequestWaits``), ``unreadable`` and ``too_many_bots``."""
    from .. import off_edit
    from ..bot_edit import TeamFileDiffers
    from ..bot_left import keys_of
    from ..mission_edit import MissionError
    from . import team_bot
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    owner = _owner(access)
    if fleet not in _committed(access.root, package.installation):
        raise AccessDenied("no_team")
    _waiting(access, package.installation)
    try:
        preview, rights, restarts, folder, review = off_edit.preview_unlabelled(package, fleet, bot)
    except TeamFileDiffers as exc:
        raise team_bot.TeamFileDiffers(exc.bot, exc.place) from None
    except MissionError as exc:
        raise AccessDenied(exc.code) from None
    _stopped(access, package, fleet)
    work, approved = _work(access, package, fleet, bot)
    alias = _in_whose_name(access, package, fleet) if approved else None
    taken = {"alias": alias, "reason": REASON, "permissions": [
        {"id": request, "scope": scope} for request, (_, scope) in sorted(approved.items())]} if alias else None
    bots, titles = restarting(access, package, fleet, frozenset(restarts)), [title for title, _ in approved.values()]
    keys = (folder / ".env").is_file() or os.path.lexists(keys_of(access.root, fleet, bot))
    card = with_names({**preview, "open": work, "projects": [name for name in preview["projects"] if os.path.lexists(
                           folder / "projects" / name)], "keys": keys, "taken_back": titles[:AGAIN_LIMIT],
                       "taken_back_more": len(titles[AGAIN_LIMIT:]), "takes_back": taken is not None,
                       "bots": bots, "expires_at": access._now() + PLAN_SECONDS},
                      access.root, package.installation, [
                          (fleet, bot), (fleet, preview["lead"]), *((one["fleet"], one["bot"]) for one in bots)])
    return TakeOff(access, package, owner, card, rights, restarts, taken, review, frozenset(approved))


class TakeOff(CardChange):
    """One planned change that takes a bot off its team, as the run asks it."""

    action, kind, begun = ACTION, "off", "bot_leaving"
    told = ("busy", "team_runs", "still_stopping")

    def __init__(self, access, package, owner, card, rights, restarts, taken, review, approved):
        super().__init__(access, package, owner, card)
        self._rights, self._restarts, self._taken, self._review = rights, restarts, taken, review
        self._approved, self.only = approved, frozenset(restarts)

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: the whole team is still stopped, ``still_right``, no
        request of the bot waits, and nothing was approved for it that the card didn't name."""
        _stopped(self.access, self.package, self.fleet)
        self.still_right()
        _, approved = _work(self.access, self.package, self.fleet, self.card["bot"]["name"])
        if not approved.keys() <= self._approved:
            raise AccessDenied("preview_lapsed")
        yield

    def apply(self):
        """Hand the reviewed change to the updater (``_hand_over``)."""
        from .. import off_edit
        return self._hand_over(lambda: off_edit.apply_off(
            self.package, self.fleet, self.card["bot"]["name"], self.request_id, self._rights, self._restarts, self._taken,
            self._review(self._taken, self.label), authorize=self.authority, guard=self._locked))


def take_back(root, package, fleet, bot_uid, taken, asked, save):
    """Take back every approval in ``taken`` (``git_update._valid_taken_back``) that still stands and is for the bot with this
    number. One that the owner has taken back since, or that was used, counts as done, so a run that was cut off goes on where
    it was.

    ``asked`` keeps the number of each one's request, written with ``save()`` before it is used: a second try is then the same
    request. If something else has the number, it gets another, once."""
    from ..request_receipts import ReceiptConflict
    from ..task_permissions import decide_permission, read_permission
    from .team_answer import _context, _snapshot
    ctx = _context(root, package, fleet, taken["alias"])
    for one in taken["permissions"]:
        for attempt in (0, 1):
            with _snapshot(root, ctx.host_uid) as conn:
                stands = read_permission(conn, one["id"], root=root, host_uid=ctx.host_uid, fleet_uid=ctx.fleet_uid)
                if (stands.state != "approved" or stands.requester.uid != bot_uid
                        or not unused(conn, ctx.host_uid, ctx.fleet_uid, one["id"])):
                    break
            if attempt or one["id"] not in asked:
                asked[one["id"]] = str(uuid4())
                save()
            try:
                decide_permission(ctx, asked[one["id"]], one["id"], decision="revoke", scope_sha256=one["scope"],
                                  reason=taken["reason"])
                break
            except ReceiptConflict:
                if attempt:
                    raise
