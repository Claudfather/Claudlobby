"""One more bot for a team that runs already, from the workspace: one card, one change.

The computer run's new-bot intent (``host_owner_setup._bot_run``) adds one bot per run, on the card ``add_bot``. The change
itself is the reviewed updater's (``bot_edit``): the team file gains that bot and its name in two lists, and every bot on
the computer restarts once all of them have finished their step. The new one starts with its team. A bot that somebody
stopped stays stopped.

- ``plan_bot`` refuses before any card, writing nothing, and makes the card.
- ``BotChange.apply`` hands the reviewed change to the updater and does not wait for the restart; the overview read tells
  where it stands (``mission_read``).

The card is made from the team's finished file and the finished permissions, never from what was asked. Its yes is the only
authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager

from .mission_read import with_names
from .owner_access import AccessDenied
from .team_projects import CardChange, _waiting, restarting

#: The card's action, and its exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
ACTION = "add_bot"
CARD_KEYS = ("asks_first", "bot", "bots", "can", "connected", "expires_at", "fleet", "lead", "nobody_changes",
             "nobody_checks", "others", "request_id")


def _lead_runs(access, package, fleet):
    """Whether the team's lead runs, and nobody asked it to stop. A new bot would start alone in a stopped team."""
    from .team_running import _bots
    return any(bot.lead and bot.state == "running" for bot in _bots(access.root, package, fleet))


def plan_bot(access, package, fleet, wanted):
    """The new bot's plan: the refusals, in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``, ``team_stopped``; then the reviewed updater's own (``bot_edit``): ``team_file_edited``,
    ``made_another_way``, ``works_alone``, ``one_job``, ``full``, ``name_text``, ``name_reads_as_person``, ``job_text``,
    ``same_name``, ``bot_waiting``, ``bot_signed_out``, ``recording_off``, ``telegram``, ``permissions``,
    ``not_editable``; then ``too_many_bots``."""
    from .. import bot_edit
    from ..mission_edit import MissionError
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _owner
    from .team_start import _committed
    owner = _owner(access)
    if fleet not in _committed(access.root, package.installation):
        raise AccessDenied("no_team")
    _waiting(access, package.installation)
    if not _lead_runs(access, package, fleet):
        raise AccessDenied("team_stopped")
    try:
        preview, rights, review = bot_edit.preview_unlabelled(package, fleet, wanted)
    except MissionError as exc:
        raise AccessDenied(exc.code) from None
    bots = restarting(access, package, fleet)
    card = with_names({**preview, "bots": bots, "expires_at": access._now() + PLAN_SECONDS}, access.root, package.installation,
                      [(fleet, preview["lead"]), *((bot["fleet"], bot["bot"]) for bot in bots)])
    return BotChange(access, package, owner, card, wanted, rights, review)


class BotChange(CardChange):
    """One planned bot, as the run asks it."""

    action, kind, begun = ACTION, "bot", "bot_joining"
    told = ("busy", "bot_waiting", "bot_signed_out")

    def __init__(self, access, package, owner, card, wanted, rights, review):
        super().__init__(access, package, owner, card)
        self._wanted, self._rights, self._review = wanted, rights, review

    @contextmanager
    def _locked(self):
        """Under the update lock, just before the change is reserved: ``still_right``, and the team still runs."""
        self.still_right()
        if not _lead_runs(self.access, self.package, self.fleet):
            raise AccessDenied("preview_lapsed")
        yield

    def apply(self):
        """Hand the reviewed bot to the updater (``_hand_over``)."""
        from .. import bot_edit
        return self._hand_over(lambda: bot_edit.apply_bot(
            self.package, self.fleet, self._wanted, self.request_id, self._rights, self._review(self.label),
            authorize=self.authority, guard=self._locked))
