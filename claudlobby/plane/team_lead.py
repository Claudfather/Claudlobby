"""Who runs a team, from the workspace: one card, one change.

The computer run's lead intent (``host_owner_setup._lead_run``) lets another bot of a running team lead it, on the card
``set_lead``. The change itself is the reviewed updater's (``lead_edit``): the two bots change places in the team file.
Every bot on the computer restarts once all of them have finished their step. A bot that somebody stopped stays stopped,
also the one that led; the new lead has to run.

- ``plan_lead`` refuses before any card, writing nothing, and makes the card.
- ``LeadChange.apply`` hands the reviewed change to the updater and does not wait for the restart; the overview read tells
  where it stands (``mission_read``).

An approval is good only for the bot that asked, and only while it leads or has the task. So a request of the earlier lead
that waits for an answer refuses the change (``request_waits``), and one that was approved and not used is named on the card
(``again``): the new lead has to ask for it anew. One that the new lead was given before, and that counts again once it
leads, is among what that bot may do more (``COUNTS_AGAIN``).

The card is made from the team's finished file and the finished permissions, never from what was asked. Its yes is the only
authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager
import time

from .mission_read import with_names
from .owner_access import AccessDenied
from .team_projects import READ_SECONDS, CardChange, _left, _waiting, bounded_title, restarting

#: The card's action, and its exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
ACTION = "set_lead"
CARD_KEYS = ("again", "again_more", "bots", "expires_at", "fleet", "lead", "leads", "nobody_changes", "nobody_checks", "open",
             "others", "request_id", "was")
#: The most requests that the card names; ``again_more`` says how many more there are.
AGAIN_LIMIT = 10
#: What the new lead may do more with an earlier approval, and the line for those that don't fit.
COUNTS_AGAIN = "Use the yes that you gave it before, for \u201c{}\u201d."
MORE_COUNT = "Use {} more that you gave it before."


class RequestWaits(AccessDenied):
    """``request_waits``, with the title of the task that the earlier lead asks about."""

    def __init__(self, title):
        super().__init__("request_waits")
        self.data = {"task_title": bounded_title(title)}


def _who(access, package, fleet):
    """``(host_uid, fleet_uid, {bot: uid})`` of this team as it is registered."""
    from ..activation_identity import read_current_identity_bindings
    from .owner_source import source_host_uid
    bound = read_current_identity_bindings(access.root, fleet, package=package)
    return source_host_uid(access.root), bound["fleet_uid"], bound["bots"]


def requests(conn, access, host_uid, fleet_uid, deadline):
    """Each request for a permission on the team's open tasks, as ``(task, request)`` (``list_task_permissions``).
    ``unreadable`` when they can't all be read before *deadline*."""
    from ..task_permissions import EMITTER, list_task_permissions
    from ..task_state import read_tasks
    # One walk over the records tells which tasks have a request at all; each of those is then read by itself.
    asks = {row[0] for row in conn.execute(
        "SELECT DISTINCT CASE WHEN json_valid(detail) THEN json_extract(detail, '$.task_id') END FROM events "
        "WHERE kind='system' AND emitter=? AND host_uid=? AND fleet_uid=? AND event='permission_requested'",
        (EMITTER, host_uid, fleet_uid))}
    for task in read_tasks(conn, fleet_uid=fleet_uid).tasks:
        if not task.open or task.task_id not in asks:
            continue
        _left(deadline)
        asked, more = list_task_permissions(conn, task.task_id, root=access.root, host_uid=host_uid, fleet_uid=fleet_uid)
        for item in asked:
            yield task, item
        if more:
            raise AccessDenied("unreadable")


def unused(conn, host_uid, fleet_uid, permission_id):
    """Whether no change went into a project with this approval."""
    from ..task_state import TASK_EMITTER
    return conn.execute(
        "SELECT 1 FROM events WHERE kind='system' AND emitter=? AND host_uid=? AND fleet_uid=? "
        "AND event='project_merged' AND detail_truncated=0 "
        "AND json_extract(detail, '$.permission_id')=? LIMIT 1",
        (TASK_EMITTER, host_uid, fleet_uid, permission_id)).fetchone() is None


def _work(access, package, fleet, lead, was):
    """``(open, again, counts)``: how much work of the team is open (``lead_edit.open_work``), and two times
    ``{request: task title}`` of what the owner approved and nobody used: for the bot ``was``, good for nothing once it
    doesn't lead, and for ``lead``, good again once it does. ``RequestWaits`` for a request of ``was`` that waits for an
    answer, ``unreadable`` when they can't all be read in time. ``lead`` is None for one that isn't on the team yet: it has
    no work and was given nothing."""
    from ..lead_edit import open_work
    from .team_answer import _snapshot
    deadline = time.monotonic() + READ_SECONDS
    try:
        host_uid, fleet_uid, uids = _who(access, package, fleet)
        mine = uids[lead] if lead is not None else None
        approved = {uids[was]: {}, mine: {}}
        with _snapshot(access.root, host_uid) as conn:
            for task, item in requests(conn, access, host_uid, fleet_uid, deadline):
                has = task.current_assignment.assignee_uid if task.current_assignment else None
                # A history that doesn't add up allows nothing, whoever leads. And what a bot asked about a task that it
                # has is good either way, but for a merge.
                if item["state"] == "unavailable" or not item["open"] or (by := item["requester"]["uid"]) not in approved or (
                        has == by and item["scope"]["action"] != "merge"):
                    continue
                if item["state"] == "pending" and by == uids[was]:
                    raise RequestWaits(task.title)
                if item["state"] == "approved" and unused(conn, host_uid, fleet_uid, item["permission_id"]):
                    approved[by][item["permission_id"]] = bounded_title(task.title)
            return open_work(conn, fleet_uid, mine, uids[was]), approved[uids[was]], approved[mine]
    except AccessDenied:
        raise
    except Exception:
        raise AccessDenied("unreadable") from None


def _runs(access, package, fleet, name):
    """Whether this bot's session answers and nobody asked it to stop. True for one that the team doesn't have: that has its
    own word."""
    from . import team_running
    bots = [bot for bot in team_running._bots(access.root, package, fleet) if bot.name == name]
    return not bots or all(bot.up and bot.state == "running" for bot in team_running._looked_at(access.root, fleet, bots))


def plan_lead(access, package, fleet, lead):
    """The plan of another lead: the refusals, in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``; then the reviewed updater's own (``lead_edit``): ``team_file_edited``, ``one_bot``,
    ``made_another_way``, ``telegram``, ``no_bot``, ``already_set``, ``bot_waiting``, ``bot_signed_out``,
    ``team_file_differs`` (``team_bot.TeamFileDiffers``), ``permissions``, ``not_editable``; then ``bot_stopped``,
    ``request_waits`` (``RequestWaits``), ``unreadable`` and ``too_many_bots``."""
    from .. import lead_edit
    from ..bot_edit import TeamFileDiffers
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
        preview, rights, review = lead_edit.preview_unlabelled(package, fleet, lead)
    except TeamFileDiffers as exc:
        raise team_bot.TeamFileDiffers(exc.bot, exc.place) from None
    except MissionError as exc:
        raise AccessDenied(exc.code) from None
    if not _runs(access, package, fleet, lead):
        raise AccessDenied("bot_stopped")
    was = preview["was"]["name"]
    work, again, counts = _work(access, package, fleet, lead, was)
    bots, titles, count = restarting(access, package, fleet), list(again.values()), list(counts.values())
    others = [{**row, "can": [*row["can"], *map(COUNTS_AGAIN.format, count[:AGAIN_LIMIT]),
                              *([MORE_COUNT.format(len(count) - AGAIN_LIMIT)] if len(count) > AGAIN_LIMIT else [])]}
              if row["bot"] == lead else row for row in preview["others"]]
    card = with_names({**preview, "others": others, "open": work, "again": titles[:AGAIN_LIMIT],
                       "again_more": len(titles[AGAIN_LIMIT:]), "bots": bots, "expires_at": access._now() + PLAN_SECONDS},
                      access.root, package.installation, [
                          (fleet, lead), (fleet, was), *((bot["fleet"], bot["bot"]) for bot in bots)])
    return LeadChange(access, package, owner, card, rights, review, frozenset((*again, *counts)))


class LeadChange(CardChange):
    """One planned change of a team's lead, as the run asks it."""

    action, kind, begun = ACTION, "lead", "lead_changing"
    told = ("busy", "bot_waiting", "bot_signed_out")

    def __init__(self, access, package, owner, card, rights, review, approved):
        super().__init__(access, package, owner, card)
        self._rights, self._review, self._approved = rights, review, approved

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: ``still_right``, the new lead still runs, no request of
        the earlier one waits, and nothing was approved for either of them that the card didn't name."""
        self.still_right()
        lead, was = self.card["lead"], self.card["was"]["name"]
        if not _runs(self.access, self.package, self.fleet, lead):
            raise AccessDenied("preview_lapsed")
        _, again, counts = _work(self.access, self.package, self.fleet, lead, was)
        if not {*again, *counts} <= self._approved:
            raise AccessDenied("preview_lapsed")
        yield

    def apply(self):
        """Hand the reviewed change to the updater (``_hand_over``)."""
        from .. import lead_edit
        return self._hand_over(lambda: lead_edit.apply_lead(
            self.package, self.fleet, self.card["lead"], self.request_id, self._rights, self._review(self.label),
            authorize=self.authority, guard=self._locked))
