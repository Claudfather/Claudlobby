"""One more bot for a team that runs already, from the workspace: one card, one change.

The computer run's new-bot intent (``host_owner_setup._bot_run``) adds one bot per run, on the card ``add_bot``. The change
itself is the reviewed updater's (``bot_edit``): the team file gains that bot and its name in two lists, and where nobody had
to share the work until then, the rules for it. Every bot on the computer restarts once all of them have finished their step.
The new one starts with its team. A bot that somebody stopped stays stopped.

- ``plan_bot`` refuses before any card, writing nothing, and makes the card.
- ``CardChange.prepare`` makes the first project of a team that has none, before the update lock.
- ``BotChange.apply`` hands the reviewed change to the updater and does not wait for the restart; the overview read tells
  where it stands (``mission_read``).

The card is made from the team's finished file and the finished permissions, never from what was asked. Its yes is the only
authority, and the change is recorded under a label made from it (``CardChange``).
"""
from contextlib import contextmanager
import time

from .mission_read import with_names
from .owner_access import AccessDenied
from .team_projects import READ_SECONDS, AddedProject, CardChange, _shown, _waiting, restarting

#: The card's action, and its exact keys; ``names`` beside them where a person gave some (``mission_read.with_names``).
ACTION = "add_bot"
CARD_KEYS = ("asks_first", "bot", "bots", "can", "connected", "expires_at", "fleet", "lead", "leads", "nobody_changes",
             "nobody_checks", "others", "project", "request_id")


class TeamFileDiffers(AccessDenied):
    """``team_file_differs``, with the bot and the place in the team's file: ``bot`` is None for one of the whole team."""

    def __init__(self, bot, place):
        super().__init__("team_file_differs")
        self.data = {"bot": bot, "place": place}


def _lead_runs(access, package, fleet):
    """Whether the team's lead runs, and nobody asked it to stop. A new bot would start alone in a stopped team."""
    from .team_running import _bots
    return any(bot.lead and bot.state == "running" for bot in _bots(access.root, package, fleet))


def _first_project(access, package, name):
    """``fleet`` -> the name of its first project: ``name`` as the person typed it, or else the first free one like the
    team's. Free is one that no team here has and that no repository holds but an empty one, which a change that ended
    left behind. ``project_exists`` when there is none. It refuses as the reviewed updater does (``bot_edit``)."""
    import yaml
    from ..active_config import read_current_config
    from ..git_projects import git_timeout
    from ..mission_edit import MissionError
    from ..team_choices import free_id
    from .team_start import _project

    def choose(fleet):
        fleets = read_current_config(access.root, installation=package.installation)["fleets"].values()
        teams = [yaml.safe_load(item["fleet"])["fleet"] for item in fleets]
        taken = {project["name"] for team in teams for some in (team.get("defaults"), *(team.get("bots") or {}).values())
                 for project in (some or {}).get("projects") or ()}

        def free(name):
            if name in taken:
                return False
            try:
                with git_timeout(READ_SECONDS):
                    _project(name)
            except AccessDenied as exc:
                if exc.code == "project_exists":
                    return False
                raise MissionError("The team's first project can't be made.", exc.code) from None
            return True
        chosen = free_id(fleet, "first-project", free) if name is None else name if free(name) else None
        if chosen is None:
            raise MissionError("A project with this name is already there.", "project_exists")
        return chosen
    return choose


def plan_bot(access, package, fleet, wanted, project=None):
    """The new bot's plan: the refusals, in the run's order, then the card. Reads only. ``project`` is the name that the
    person gave the team's first project; it counts only for a team that gets one with the bot.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``busy`` (an update has not
    ended), ``goal_unsent``, ``team_stopped``; then the reviewed updater's own (``bot_edit``): ``team_file_edited``,
    ``made_another_way``, ``works_alone``, ``one_job``, ``full``, ``name_text``, ``name_reads_as_person``, ``job_text``,
    ``same_name``, ``bot_waiting``, ``bot_signed_out``, ``recording_off``, ``project_exists``, ``project_unavailable``,
    ``team_file_differs`` (``TeamFileDiffers``), ``telegram``, ``permissions``, ``not_editable``; then ``too_many_bots`` and
    those of the first project's copies (``AddedProject``)."""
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
        preview, rights, review = bot_edit.preview_unlabelled(package, fleet, wanted, _first_project(access, package, project))
    except bot_edit.TeamFileDiffers as exc:
        raise TeamFileDiffers(exc.bot, exc.place) from None
    except MissionError as exc:
        raise AccessDenied(exc.code) from None
    bots, first, added = restarting(access, package, fleet), preview["project"], None
    if first is not None:
        added = AddedProject(access, package, fleet, first, new=True, deadline=time.monotonic() + READ_SECONDS)
        preview["project"] = {"name": first, "origin": _shown({"local": str(added.path)})}
    card = with_names({**preview, "bots": bots, "expires_at": access._now() + PLAN_SECONDS}, access.root, package.installation,
                      [(fleet, preview["lead"]), *((bot["fleet"], bot["bot"]) for bot in bots)])
    return BotChange(access, package, owner, card, added, wanted, rights, review)


class BotChange(CardChange):
    """One planned bot, as the run asks it."""

    action, kind, begun = ACTION, "bot", "bot_joining"
    told = ("busy", "bot_waiting", "bot_signed_out")

    def __init__(self, access, package, owner, card, added, wanted, rights, review):
        super().__init__(access, package, owner, card, added)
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
            self.package, self.fleet, self._wanted, self.added and self.added.name, self.request_id, self._rights,
            self._review(self.label), authorize=self.authority, guard=self._locked))
