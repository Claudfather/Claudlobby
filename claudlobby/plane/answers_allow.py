"""Answering a running team's questions, allowed from the workspace on one card.

The start of a new team gives the connected person two permissions with one yes: to write to the team, and to answer
the questions its bots ask. A team whose start gave the first alone got the second only in the computer's terminal
(``host owner connect``, ``host owner allow-actions``). The computer run's ``allow_answers`` intent
(``host_owner_setup._answers_run``) gives it to one team, on one card.

It gives nobody anything new to reach. The permission is written for the person, and under the name, that the team's
permission for messages holds, and only while that one stands row for row as it stood for the card. A team without
it is refused, and nobody is registered here.

- ``plan_answers`` refuses in the run's order and makes the card. It reads only. Where answers are allowed already
  it has no card but the answer (``said``).
- ``AnswersAllowed.allow`` runs at the yes: the check and the write are one transaction, so nothing is written
  under a card that no longer holds.

Nothing here takes the permission back: ``host owner revoke-answers --target-fleet NAME`` does, and ``host owner
revoke-messages --target-fleet NAME`` with it.
"""
from __future__ import annotations

from .mission_read import with_names
from .owner_access import ACTION_DENIALS, AccessDenied, AccessUnavailable

ACTION = "allow_answers"
#: The card's keys. ``names`` joins them where the person gave the team a name.
CARD_KEYS = ("alias", "app_user_id", "effects", "expires_at", "fleet", "host_uid", "issuer", "operational_origin",
             "principal", "workspace_id")
#: What the card's first line says the yes does, and what it doesn't. Its second says what a bot makes of an answer,
#: as the terminal says before the same permission, and its third how long that lasts and where it ends.
DOES = "answer the questions of this team's bots from the website, as {name},"
LIMITS = "an answer approves nothing: a merge, a deployment, spending and a deletion keep their own approval"
TAKEN = "A bot takes an answer as your own words, and as a yes to what it asked."
#: The whole line to type, with the team's name in it: a person knows no other name for the team.
LASTS = ("It lasts until it is taken back in this computer's terminal, with "
         "`claudlobby host owner revoke-answers --target-fleet {fleet}`.")


def _held(access, conn, owner, fleet_uid, action):
    """The team's permission for ``action`` as it stands under ``owner``, or None."""
    try:
        return access._action_grant(conn, owner, fleet_uid, action)
    except AccessDenied as exc:
        if exc.code != ACTION_DENIALS[action]:
            raise
        return None


def plan_answers(access, package, fleet):
    """The plan of one press: the refusals in the run's order, then the card. Reads only.

    ``setup_denied`` (the owner or the workspace link is not active) and ``no_team`` (not a team this computer runs).
    No card when answers are allowed already, under whatever name: the answer says so (``said``). Then
    ``messages_not_allowed`` (the person may not write to this team, so there is nobody to give it to), ``no_alias``
    (the records no longer know that person as the permission names them) and ``busy`` while an update hasn't ended."""
    from ..active_config import runtime_read_stamp
    from ..activation_identity import read_current_identity_bindings
    from ..activation_state import ActivationError
    from .owner_setup import PLAN_SECONDS
    from .owner_start import for_whom
    from .team_answer import _context, _owner
    from .team_running import _busy
    from .team_start import _committed
    root = access.root
    _owner(access)
    stamp = runtime_read_stamp(root, package=package)  # first: a configuration nobody can read is no "no_team"
    if fleet not in _committed(root, package.installation):
        raise AccessDenied("no_team")
    try:
        fleet_uid = read_current_identity_bindings(root, fleet, package=package)["fleet_uid"]
    except ActivationError as exc:  # a committed team without its recorded names: nobody can say whose it is
        raise AccessUnavailable("the team's recorded names cannot be read") from exc
    with access._connection() as conn:
        under = access.connected().standing(conn)
        owner, link = access._grant(conn), access.workspace()._binding(conn)
        answers, messages = (_held(access, conn, owner, fleet_uid, action) for action in ("answer", "message"))
    plan = AnswersAllowed(access, package, fleet, under, stamp, messages)
    if answers is not None:
        plan.said = {"state": "answers_allowed", "fleet": fleet}
        return plan
    if messages is None:
        raise AccessDenied("messages_not_allowed")
    person = _context(root, package, fleet, messages.actor_alias)
    if (person.host_uid, person.fleet_uid, person.caller.uid) != (owner.host_uid, fleet_uid, messages.actor_uid):
        raise AccessDenied("no_alias")
    if _busy(package.installation):
        raise AccessDenied("busy")
    plan.expires_at = access._now() + PLAN_SECONDS
    does = DOES.format(name=messages.actor_alias.removeprefix("human:"))
    card = {"fleet": fleet, "alias": messages.actor_alias, "expires_at": plan.expires_at, **for_whom(link, does, LIMITS)}
    card["effects"] = [*card["effects"], TAKEN, LASTS.format(fleet=fleet)]
    plan.card = with_names(card, root, package.installation, ())
    return plan


class AnswersAllowed:
    """One press, as the run carries it out: its card and what that stood on, or the answer it has already."""

    def __init__(self, access, package, fleet, under, stamp, messages):
        self.access, self.package, self.fleet = access, package, fleet
        self._under, self._stamp, self._messages = under, stamp, messages
        self.card = self.expires_at = self.said = None

    def allow(self):
        """At the yes: write the permission, in one transaction with the check that all the card stood on still
        holds. That is the owner and the workspace link, the computer's committed configuration, so also the team,
        and the permission for messages with its person, its name and its own mark: one that was taken back and given
        again is another. ``preview_lapsed`` otherwise, and ``busy`` while an update keeps this computer; neither
        wrote anything. Answers that somebody allowed meanwhile under the same name stay as they are."""
        from ..activation_state import ActivationError
        from ..command_result import CommandFailure
        from ..runtime_admission import RuntimeIdentity, mutation_admission
        access, shown = self.access, self._messages
        try:
            with mutation_admission(access.root, identity=RuntimeIdentity.current()):
                try:
                    self._stamp.check(access.root, package=self.package)
                    with access._connection(write=True) as conn:
                        if (access.connected().standing(conn) != self._under
                                or _held(access, conn, access._grant(conn), shown.fleet_uid, "message") != shown):
                            raise AccessDenied("preview_lapsed")
                        access._allow_action_in(conn, "answer", shown.owner, shown.fleet_uid, shown.actor_uid,
                                                shown.actor_alias)
                except (AccessDenied, CommandFailure):
                    raise AccessDenied("preview_lapsed") from None
        except ActivationError:
            raise AccessDenied("busy") from None
        return {"state": "answers_allowed", "fleet": self.fleet}
