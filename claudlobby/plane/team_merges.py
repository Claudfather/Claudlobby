"""A team that merges a checked change into its own projects without asking the person each time.

``git_projects.merge_checked`` does the merge and looks at everything it needs. Here is the rest of it: the workspace's
card that lets a team do so, or has it ask again (the computer run's ``checked_merges`` intent, the same grant as
``host owner allow-checked-merges`` and ``revoke-checked-merges``), and the merges that a team's room shows.
Nothing restarts for it: the merge reads the grant when it is made.
"""
from __future__ import annotations

import json

from .mission_read import with_names
from .owner_access import AccessDenied

ALLOW, ASK = DO = ("allow", "ask")
#: Merges a room's read carries, the newest.
SHOWN = 20


def crew(fleet) -> dict:
    """Who a team's checked merges rest on now, and what they reach: its ``lead``, the ``checkers`` beside it, and the
    ``projects`` that the lead has on this computer."""
    from ..review_queries import checkers
    found = checkers({bot: config.role for bot, config in fleet.bots.items()}) - {fleet.manager}
    return {"lead": fleet.manager, "checkers": sorted(found),
            "projects": sorted(project.name for project in fleet.bots[fleet.manager].projects if project.local is not None)}


def plan_merges(access, package, fleet, do):
    """The plan of one press: the refusals in the run's order, then its card. Reads only.

    ``setup_denied`` (the owner or the workspace binding is not active), ``no_team``, ``already_set``; and to let the
    team merge, ``no_alias`` (nobody's name is kept for this team, so the yes would be nobody's) and ``no_checker``
    (no bot beside the lead checks its work)."""
    from ..active_config import resolve_active_context, runtime_read_stamp
    from .owner_setup import PLAN_SECONDS
    from .team_answer import _aliases, _bindings, _context, _owner
    from .team_start import _committed
    root, owner = access.root, _owner(access)
    stamp = runtime_read_stamp(root, package=package)
    if fleet not in _committed(root, package.installation):
        raise AccessDenied("no_team")
    fleet_uid = _bindings(root, package, fleet)[1]
    pairing = access.current_grant()
    grant = next((it for it in access.local_action_status().merge_grants if it.fleet_uid == fleet_uid), None)
    if (grant is not None) == (do == ALLOW):
        raise AccessDenied("already_set")
    card, person = {"fleet": fleet, "expires_at": access._now() + PLAN_SECONDS}, None
    if do == ALLOW:
        alias = _aliases(access, package.installation)[0].get(fleet)
        if alias is None:
            raise AccessDenied("no_alias")
        person = _context(root, package, fleet, alias).caller
        card |= crew(resolve_active_context(root=root, fleet=fleet, package=package).fleet)
        if not card["checkers"]:
            raise AccessDenied("no_checker")
    shown = [(fleet, bot) for bot in (card.get("lead"), *card.get("checkers", ())) if bot]
    return MergesChange(access, package, do, with_names(card, root, package.installation, shown),
                        (owner, stamp, pairing, grant), fleet_uid, person)


class MergesChange:
    """One press, as ``host_owner_setup._change_run`` carries it out: its card and what that stood on."""

    def __init__(self, access, package, do, card, stood, fleet_uid, person):
        self.access, self.package, self.do, self.card = access, package, do, card
        self.action = "allow_checked_merges" if do == ALLOW else "ask_before_merges"
        self.expires_at = card["expires_at"]
        self._owner, self._stamp, self._pairing, self._grant = stood
        self._fleet_uid, self._person = fleet_uid, person

    def approved(self, _digest, _expires_at):
        """Nothing outlives this run that would have to name its card."""

    def stands(self):
        """When the yes arrives: ``preview_lapsed`` unless the owner, the workspace binding and the computer's committed
        configuration, so also the team's bots and projects, are what they were for the card."""
        from ..command_result import CommandFailure
        from .team_answer import _owner
        try:
            if _owner(self.access) != self._owner:
                raise AccessDenied("preview_lapsed")
            self._stamp.check(self.access.root, package=self.package)
        except (AccessDenied, CommandFailure):
            raise AccessDenied("preview_lapsed") from None

    def prepare(self):
        return False

    def apply(self):
        """Write the grant or end it; ``preview_lapsed`` when the pairing or the grant changed meanwhile."""
        try:
            if self.do == ALLOW:
                self.access.allow_checked_merges(expected_owner=self._pairing, fleet_uid=self._fleet_uid,
                                                 actor_uid=self._person.uid, actor_alias=self._person.alias)
            else:
                self.access.revoke_checked_merges(expected_owner=self._pairing, fleet_uid=self._fleet_uid,
                                                  expected_grant=self._grant)
        except AccessDenied:
            raise AccessDenied("preview_lapsed") from None
        return {"state": "merges_allowed" if self.do == ALLOW else "merges_ask", "fleet": self.card["fleet"]}


def merging(root):
    """The teams, by uid, that merge checked changes without asking now, or None when that can't be read."""
    from .owner_access import AccessUnavailable, OwnerAccess
    try:
        return OwnerAccess(root).merging_teams()
    except AccessUnavailable:
        return None


def room_merges(conn, *, root, host_uid, fleet_uid) -> dict:
    """The newest merges that ``claudlobby project merge`` made for one team, newest first: ``checked_by`` has the bots
    that checked one the team made by itself, and nobody for one that a person approved. Only a proven one counts."""
    from ..finished_tasks import TITLE, shortened
    from ..task_permissions import proven_intent
    from ..task_queries import TaskQueryError
    from ..task_state import TASK_EMITTER, _rows
    found = _rows(conn, "SELECT * FROM events INDEXED BY idx_events_fleet_system WHERE kind='system' AND fleet_uid=? "
                  "AND host_uid=? AND event='project_merged' AND emitter=? AND detail_truncated=0 "
                  "ORDER BY ingest_seq DESC LIMIT ?", (fleet_uid, host_uid, TASK_EMITTER, SHOWN + 1))
    merges, unread = [], False
    for row in found[:SHOWN]:
        try:
            data = json.loads(row["detail"])
            proof = proven_intent(root, conn, row, data["operation_request_id"], "project.merge",
                                  caller_uid=row["subject_uid"])
            told = {key: data[key] for key in ("project", "branch", "commit", "task_id")}
            by, checked = row["subject_alias"].rpartition("/")[2], list(data.get("checked_by") or ())
        except TaskQueryError:
            proof = None
        except (ValueError, TypeError, KeyError, AttributeError):
            continue  # nothing this owner writes
        if proof is None:
            unread = True
        elif proof:
            title = conn.execute("SELECT title FROM work_items WHERE work_item_id=?", (told["task_id"],)).fetchone()
            merges.append({"event_id": row["event_id"], "at": row["occurred_at"], "by": by, "checked_by": checked, **told,
                           "task_title": shortened(title[0], TITLE) if title else None})
    return {"merges": merges, "merges_window": {"limit": SHOWN, "truncated": len(found) > SHOWN, "unread": unread}}
