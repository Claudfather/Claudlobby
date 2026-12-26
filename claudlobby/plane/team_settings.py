"""A team or one of its bots changed from the workspace: one card for its name, its mission, and a bot's voice and model.

The computer run's settings intent (``host_owner_setup._settings_run``) makes one change per run, on the card
``change_settings``, whatever number of fields a person changed. The change itself is the reviewed updater's
(``settings_edit``): only those fields of the team file change, and every bot on the computer restarts once all of them
have finished their step. A bot that somebody stopped stays stopped.

- ``plan_settings`` refuses before any card, writing nothing, and makes the card.
- ``SettingsChange.apply`` hands the reviewed change to the updater and does not wait for the restart; the overview
  read tells where it stands (``mission_read``).

The card's yes is the only authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager

from .mission_read import SHOWN, with_names
from .owner_access import AccessDenied
from .team_projects import CardChange, _waiting, restarting

#: The card's action, and its exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
ACTION = "change_settings"
CARD_KEYS = ("bots", "changes", "expires_at", "fleet", "request_id", "target")
#: Who the history of a mission names for a change made here.
BY = "workspace"


def _shown(key, change):
    """One field as the card has it: its value before and after, and of a mission whether there was more of it."""
    old = change["old"]
    return {"old": old[:SHOWN] if old else old, "new": change["new"],
            **({"more": len(old) > SHOWN} if key == "mission" else {})}


def plan_settings(access, package, fleet, target, wanted):
    """The change's plan: the refusals, in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``; then the reviewed updater's own (``settings_edit``): ``mission_text``,
    ``team_file_edited``, ``no_bot``, ``name_text``, ``name_reads_as_person``, ``same_name``, ``already_set``,
    ``not_editable``; then ``too_many_bots``. A field that is set so already is not on the card."""
    from .. import settings_edit
    from ..mission_edit import MissionError
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    owner = _owner(access)
    if fleet not in _committed(access.root, package.installation):
        raise AccessDenied("no_team")
    _waiting(access, package.installation)
    try:
        preview, review = settings_edit.preview_unlabelled(package, fleet, target, wanted)
    except MissionError as exc:
        raise AccessDenied(exc.code) from None
    bots, changes = restarting(access, package, fleet), preview["changes"]
    card = {"bots": bots, "changes": {key: _shown(key, change) for key, change in changes.items()},
            "expires_at": access._now() + PLAN_SECONDS, "fleet": fleet, "request_id": preview["request_id"],
            "target": target}
    about = [] if target == "team" else [(fleet, target.removeprefix("bot:"))]
    return SettingsChange(access, package, owner,
                          with_names(card, access.root, package.installation,
                                     [*about, *((bot["fleet"], bot["bot"]) for bot in bots)]),
                          {key: change["new"] for key, change in changes.items()}, review)


class SettingsChange(CardChange):
    """One planned change, as the run asks it."""

    action = ACTION

    def __init__(self, access, package, owner, card, values, review):
        super().__init__(access, package, owner, card)
        self._values, self._review = values, review

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: no team's goal is waiting to be sent, and no bot
        restarts that the card didn't name (``preview_lapsed``)."""
        from .team_start import finish_waits, team_state
        installation = self.package.installation
        if finish_waits(self.access, installation, team_state(self.access, installation)):
            raise AccessDenied("goal_unsent")
        self.names_all()
        yield

    def apply(self):
        """Hand the reviewed change to the updater; returns ``{"state": "settings_changing", "request_id"}`` at once.

        It checks everything again under its lock: anything changed since the card is ``preview_lapsed``, an update
        begun meanwhile ``busy``. A failure after the change was reserved is ``change_unconfirmed``: the overview
        read tells where it stands."""
        from .. import settings_edit
        from ..mission_edit import MissionError
        if self.label is None:
            raise AccessDenied("invalid_request")
        try:
            settings_edit.apply_settings(self.package, self.fleet, self.card["target"], self._values, self.request_id,
                                         self._review(self.label), authorize=self.authority, guard=self._locked, by=BY)
        except MissionError as exc:
            raise AccessDenied(exc.code if exc.code in ("busy", "already_set") else "preview_lapsed") from None
        except AccessDenied:
            raise
        except BaseException:  # also a signal: the computer goes on with a change that it took on
            if self._reserved():
                raise AccessDenied("change_unconfirmed") from None
            raise
        return {"state": "settings_changing", "request_id": self.request_id}
