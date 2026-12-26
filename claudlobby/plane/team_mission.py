"""A mission changed from the workspace: one card sets the words of a team, or of one of its bots.

The computer run's mission intent (``host_owner_setup._mission_run``) makes one change per run, on the card
``change_mission``. The change itself is the reviewed updater's (``mission_edit``), the same that ``config mission
preview`` and ``recompose`` make: one field of the team file changes, and every bot on the computer restarts once all
of them have finished their step. A bot that somebody stopped stays stopped.

- ``plan_mission`` refuses before any card, writing nothing, and makes the card.
- ``MissionChange.apply`` hands the reviewed change to the updater and does not wait for the restart; the overview
  read tells where it stands (``mission_read``).

The card's yes is the only authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager

from .mission_read import SHOWN
from .owner_access import AccessDenied
from .team_projects import RESTART_LIMIT, CardChange, _waiting

#: The card's action, and its exact keys.
ACTION = "change_mission"
CARD_KEYS = ("bots", "expires_at", "fleet", "more", "new", "old", "request_id", "target")
#: Who the history of a mission names for a change made here.
BY = "workspace"


def _bots(access, package, fleet):
    """The bots that the change restarts, this team's first: those that nobody stopped, each with its step."""
    from . import team_running
    from .team_start import _committed
    fleets = sorted(_committed(access.root, package.installation), key=lambda name: (name != fleet, name))
    return [{"bot": bot.name, "fleet": name, "step": bot.step} for name in fleets
            for bot in team_running._looked_at(access.root, name, team_running._bots(access.root, package, name))
            if bot.state != "stopped"]


def plan_mission(access, package, fleet, target, text):
    """The change's plan: the refusals, in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``; then the reviewed updater's own (``MissionError.code``): ``no_bot``, ``mission_text``,
    ``team_file_edited``, ``not_editable``, ``already_set``; then ``too_many_bots``."""
    from .. import mission_edit
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    owner = _owner(access)
    if fleet not in _committed(access.root, package.installation):
        raise AccessDenied("no_team")
    _waiting(access, package.installation)
    try:
        preview, review = mission_edit.preview_unlabelled(package, fleet, text, target=target)
    except mission_edit.MissionError as exc:
        raise AccessDenied(exc.code) from None
    bots = _bots(access, package, fleet)
    if len(bots) > RESTART_LIMIT:
        raise AccessDenied("too_many_bots")
    old = preview["old"]
    return MissionChange(access, package, owner, {
        "bots": bots, "expires_at": access._now() + PLAN_SECONDS, "fleet": fleet, "more": len(old) > SHOWN,
        "new": text, "old": old[:SHOWN], "request_id": preview["request_id"], "target": target}, review)


class MissionChange(CardChange):
    """One planned change of a mission, as the run asks it."""

    action = ACTION

    def __init__(self, access, package, owner, card, review):
        super().__init__(access, package, owner, card)
        self._review = review

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: no team's goal is waiting to be sent, and no bot
        restarts that the card didn't name (``preview_lapsed``)."""
        from .team_start import finish_waits, team_state
        installation = self.package.installation
        if finish_waits(self.access, installation, team_state(self.access, installation)):
            raise AccessDenied("goal_unsent")
        named, now = ({(bot["fleet"], bot["bot"]) for bot in bots}
                      for bots in (self.card["bots"], _bots(self.access, self.package, self.fleet)))
        if now - named:
            raise AccessDenied("preview_lapsed")
        yield

    def apply(self):
        """Hand the reviewed change to the updater; returns ``{"state": "mission_changing", "request_id"}`` at once.

        It checks everything again under its lock: anything changed since the card is ``preview_lapsed``, an update
        begun meanwhile ``busy``. A failure after the change was reserved is ``change_unconfirmed``: the overview
        read tells where it stands."""
        from .. import mission_edit
        from ..git_update import UpdateBusyError
        if self.label is None:
            raise AccessDenied("invalid_request")
        try:
            mission_edit.recompose_mission(self.package, self.fleet, self.card["new"], self.request_id,
                                           self._review(self.label), target=self.card["target"],
                                           authorize=self.authority, guard=self._locked, by=BY)
        except mission_edit.MissionError as exc:
            raise AccessDenied(exc.code if exc.code in ("busy", "already_set") else "preview_lapsed") from None
        except UpdateBusyError:
            raise AccessDenied("busy") from None
        except AccessDenied:
            raise
        except Exception:
            if self._reserved():
                raise AccessDenied("change_unconfirmed") from None
            raise
        return {"state": "mission_changing", "request_id": self.request_id}
