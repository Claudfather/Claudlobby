"""Org chart — the fleet's reporting tree, a pure read over the fleet
keyframe (Phase-6 surface; F8 deferred it, the data has been recorded
since chunk A).

The fleet keyframe carries ``manager``, ``groups`` (name/manager/members)
and ``org_edges`` (``{bot, reports_to}`` per bot). This module folds the
edges into a tree: roots are bots whose ``reports_to`` is empty or names
someone outside the roster; a reporting CYCLE (a→b→a — a declaration
error the validator may not catch) is cut rather than recursed, and
disclosed, so a bad fleet.yaml can never hang the view.
"""

from __future__ import annotations

from collections import defaultdict

from . import registry_read as _rr
from .queries import not_sentinel_sql


def org_tree(conn, fleet: str | None = None) -> dict | None:
    """The reporting tree for one fleet (the first keyframed fleet when
    ``fleet`` is None). None = no fleet keyframe yet (absent ≠ empty)."""
    available = sorted(r[0] for r in conn.execute(
        "SELECT alias FROM identity_registry WHERE kind='fleet'"
        f" AND {not_sentinel_sql()}"))
    if fleet is None:
        # deterministic: the first fleet by name, with the choice disclosed
        fleet = available[0] if available else None
        if fleet is None:
            return None
    ents = [e for e in _rr.current_entities(conn, entity_type="fleet", fleet=fleet)
            if e["entity_alias"] == fleet]
    if not ents:
        return None          # an unknown fleet is typed absent, never another fleet's tree
    ent = ents[0]
    p = ent.get("payload") or {}
    # org_edges is typed list[dict] at the contract — the INNER shape is not,
    # so a non-string `bot` or a dict `reports_to` reaches this reader (lens:
    # TypeError → HTTP 500 on a contract-valid keyframe). Skip and DISCLOSE
    # a malformed edge rather than crash the operator's view.
    malformed = 0
    malformed_bots: list[str] = []   # NAMED, so "2 malformed" and "x is a root" connect
    edges = []
    for e in (p.get("org_edges") or []):
        if (isinstance(e, dict) and isinstance(e.get("bot"), str) and e["bot"]
                and (e.get("reports_to") is None or isinstance(e.get("reports_to"), str))):
            edges.append(e)
        else:
            malformed += 1
            b = e.get("bot") if isinstance(e, dict) else None
            if isinstance(b, str) and b:
                malformed_bots.append(b)
    # truthiness too: an empty-string roster entry is contract-valid (no
    # min_length) and rendered as a phantom root (round-2 lens)
    roster = {b for b in (p.get("roster") or [e["bot"] for e in edges]) if isinstance(b, str) and b}
    edged = {e["bot"] for e in edges}
    children: dict[str, list] = defaultdict(list)
    for e in edges:
        if e.get("reports_to") in roster and e["bot"] not in children[e["reports_to"]]:
            children[e["reports_to"]].append(e["bot"])   # a duplicate edge lists once
    # roots: no reports_to, reports_to outside the roster, OR a roster bot
    # with no edge at all — that bot must not vanish from the chart (probed)
    roots = sorted({e["bot"] for e in edges
                    if not e.get("reports_to") or e["reports_to"] not in roster}
                   | (roster - edged))
    cycles: list[str] = []

    def node(bot: str, seen: frozenset) -> dict:
        if bot in seen:
            cycles.append(bot)
            return {"bot": bot, "reports": [], "cycle": True}
        return {"bot": bot,
                "reports": [node(c, seen | {bot})
                            for c in sorted(children.get(bot, []))]}

    tree = [node(r, frozenset()) for r in roots]
    # a pure cycle among EDGED bots (no root at all) would otherwise vanish:
    # surface it as a cycle. Roster bots with no edge are roots above, never
    # cycles (a mutant that dropped the roots clause re-added them here AS
    # cycles and stayed green — the pin now asserts cycles == [])
    reached = set()

    def walk(n):
        reached.add(n["bot"])
        for c in n["reports"]:
            walk(c)
    for n in tree:
        walk(n)
    orphaned = sorted(edged - reached)
    for b in orphaned:
        cycles.append(b)
        tree.append(node(b, frozenset({b})))
    return {"fleet": ent["entity_alias"], "display_name": p.get("display_name"),
            "manager": p.get("manager"),
            "groups": p.get("groups") or [], "roots": tree,
            "bots": len(roster | edged), "cycles": sorted(set(cycles)),
            "malformed_edges": malformed, "malformed_bots": sorted(set(malformed_bots)),
            "available": available, "last_seen": ent.get("occurred_at")}
