"""Fleet inventory + per-bot equipment (#1405) — the query layer and its two
endpoints, over a REAL registry scan ingested through emit_batch.

Laws pinned: the inventory is a pure read over chunk B's F11-validated
doors (a tombstoned bot is gone); ``used_by`` is derived by joining each
library item's (category, name) against every bot's equipment; an item no
bot equips still appears with used_by=[] (a fact, not an omission); the
equipment door returns the current composition plus consecutive field-
level diffs across the bot's history; a bot with no keyframe is a TYPED
idle state, never a blank {}.
"""

from __future__ import annotations

from tests.plane_setup import initialize_plane

from tests.package_fixtures import source_package
from pathlib import Path

from claudlobby.plane.db import connect, db_path
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.inventory import bot_equipment, fleet_inventory
from claudlobby.plane.retention import PRUNABLE_SYSTEM_EVENTS

FLEET = "f"


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    return root


def _bot(alias, *, skills, mcp=(), guardrails=(), reports_to=None,
         model="opus", scan="s1", mission=None):
    return {"event_type": "registry_snapshot", "emitter": "t", "fleet": FLEET,
            "payload": {"entity_type": "bot", "entity_alias": alias,
                        "cause": "generate", "scan_id": scan,
                        "payload": {
                            "alias": alias, "account": "a", "service": "svc",
                            "model": model,
                            "equipment": {"skills": list(skills),
                                          "mcp": list(mcp),
                                          "guardrails": list(guardrails)},
                            "posture": {"permissions_mode": "plan",
                                        "tool_allow": ["Read"],
                                        "tool_deny": []},
                            "org": {"reports_to": reports_to, "manages": [],
                                    "mission": mission, "group": None},
                            "composed_hashes": {"CLAUDE.md": "h1"},
                            "declared_hash": "d", "schema_version": "1"}}}


def _lib(category, name, scan="s1"):
    alias = f"shared/{category}/{name}"
    return {"event_type": "registry_snapshot", "emitter": "t", "fleet": FLEET,
            "payload": {"entity_type": "library_item", "entity_alias": alias,
                        "cause": "generate", "scan_id": scan,
                        "payload": {"category": category, "name": name,
                                    "source_tier": "shared",
                                    "content_hash": "c", "title": None,
                                    "description": None,
                                    "declared_hash": "d",
                                    "schema_version": "1"}}}


def _proj(key, title, scan="s1"):
    return {"event_type": "registry_snapshot", "emitter": "t", "fleet": FLEET,
            "payload": {"entity_type": "project",
                        "entity_alias": f"{FLEET}/{key}",
                        "cause": "generate", "scan_id": scan,
                        # tier is a closed enum + validation_hash required
                        # (ProjectPayload contract; matches the live capture)
                        "payload": {"key": key, "title": title,
                                    "repos": ["r1", "r2"], "tier": "review",
                                    "validation_hash": "v",
                                    "declared_hash": "d",
                                    "schema_version": "1"}}}


def _done(scan="s1", complete=True):
    # the REAL scan_completed shape (copied from the registry_read fixture,
    # not reconstructed — a from-memory version failed the Declaration
    # contract, the fixtures-certifying-non-reality class)
    return {"event_type": "declaration", "emitter": "t", "fleet": FLEET,
            "payload": {"event": "scan_completed", "subject_kind": "host",
                        "subject": "h1", "scan_id": scan, "scope": FLEET,
                        "counts": {}, "complete": complete}}


def _seed(root):
    initialize_plane(root)
    emit_batch(root, [
        _bot(f"bot:{FLEET}/erlich", skills=("dispatch", "pulse"),
             mcp=("github",), guardrails=("no-push-main",),
             mission="run the fleet"),
        _bot(f"bot:{FLEET}/dinesh", skills=("pulse",),
             reports_to="erlich"),
        _lib("skills", "dispatch"), _lib("skills", "pulse"),
        _lib("skills", "orphan-skill"),          # nobody equips it
        _lib("mcp", "github"), _lib("guardrails", "no-push-main"),
        _proj("surfaces", "Product surfaces"),
        _done(),
    ])


def test_inventory_rolls_up_bots_projects_and_library_in_use(tmp_path):
    root = _root(tmp_path)
    _seed(root)
    conn = connect(db_path(root))
    try:
        inv = fleet_inventory(conn, FLEET)
    finally:
        conn.close()
    assert [b["short"] for b in inv["bots"]] == ["dinesh", "erlich"]
    erlich = next(b for b in inv["bots"] if b["short"] == "erlich")
    assert erlich["counts"]["skills"] == 2
    assert erlich["counts"]["mcp"] == 1
    assert erlich["mission"] == "run the fleet"
    dinesh = next(b for b in inv["bots"] if b["short"] == "dinesh")
    assert dinesh["reports_to"] == "erlich"
    assert [p["key"] for p in inv["projects"]] == ["surfaces"]
    lib = {(r["category"], r["name"]): r["used_by"] for r in inv["library"]}
    assert lib[("skills", "pulse")] == ["dinesh", "erlich"]   # both equip it
    assert lib[("skills", "dispatch")] == ["erlich"]
    assert lib[("skills", "orphan-skill")] == []              # present, unused
    assert inv["counts"] == {"bots": 2, "projects": 1, "library": 5,
                             "library_in_use": 4}


def _team(manager, alias=FLEET, scan="s1"):
    return {"event_type": "registry_snapshot", "emitter": "t", "fleet": alias,
            "payload": {"entity_type": "fleet", "entity_alias": alias,
                        "cause": "generate", "scan_id": scan,
                        "payload": {"alias": alias, "service_prefix": "com.t",
                                    "manager": manager, "mission": None,
                                    "mission_file": None, "groups": [],
                                    "org_edges": [], "roster": [],
                                    "defaults_summary": {"model": "opus", "effort": None,
                                                         "account": "default",
                                                         "list_tier_hashes": {}},
                                    "env_keys": [], "jobs": [],
                                    "plugins_additional": [], "vault_binding": {},
                                    "telegram": {}, "declared_hash": "d",
                                    "schema_version": "1"}}}


def test_every_bot_says_who_its_own_team_names_as_manager(tmp_path):
    """`reports_to` is optional: it is null for the manager and for a bot whose
    file says nothing, so on its own it can't say who leads. Two teams may both
    have an `erlich`; each row has its own team's manager. A team whose record
    is missing or names nobody has null, never another team's."""
    root = _root(tmp_path)
    _seed(root)

    def of(fleet, *events):
        return [{**event, "fleet": fleet} for event in (*events, _done(f"{fleet}1"))]
    emit_batch(root, [
        _team("erlich"), _bot(f"bot:{FLEET}/jian", skills=()),
        *of("g", _team("gwart", "g", "g1"), _bot("bot:g/erlich", skills=(), scan="g1"), _bot("bot:g/gwart", skills=(), scan="g1")),
        *of("unnamed", _team("", "unnamed", "unnamed1"), _bot("bot:unnamed/ada", skills=(), scan="unnamed1")),
        *of("unrecorded", _bot("bot:unrecorded/ada", skills=(), scan="unrecorded1")),
    ])
    conn = connect(db_path(root))
    try:
        one, every = fleet_inventory(conn, FLEET), fleet_inventory(conn, None)
        alone = {bot["alias"]: bot_equipment(conn, bot["alias"])["manager"] for bot in every["bots"]}
    finally:
        conn.close()
    assert {b["short"]: (b["reports_to"], b["manager"]) for b in one["bots"]} == {
        "dinesh": ("erlich", "erlich"), "erlich": (None, "erlich"), "jian": (None, "erlich")}
    said = {b["alias"]: b["manager"] for b in every["bots"]}
    assert said == alone == {
        f"bot:{FLEET}/dinesh": "erlich", f"bot:{FLEET}/erlich": "erlich", f"bot:{FLEET}/jian": "erlich",
        "bot:g/erlich": "gwart", "bot:g/gwart": "gwart", "bot:unnamed/ada": None, "bot:unrecorded/ada": None}


def test_a_tombstoned_bot_leaves_the_inventory(tmp_path):
    """F11: the inventory reads the validated current set — a bot
    tombstoned by a COMPLETE scan is gone."""
    root = _root(tmp_path)
    _seed(root)
    emit_batch(root, [
        {"event_type": "registry_snapshot", "emitter": "t", "fleet": FLEET,
         "payload": {"entity_type": "bot", "entity_alias": f"bot:{FLEET}/dinesh",
                     "cause": "generate", "scan_id": "s2", "tombstone": True}},
        _bot(f"bot:{FLEET}/erlich", skills=("dispatch", "pulse"),
             mcp=("github",), guardrails=("no-push-main",), scan="s2"),
        _done("s2"),
    ])
    conn = connect(db_path(root))
    try:
        inv = fleet_inventory(conn, FLEET)
    finally:
        conn.close()
    assert [b["short"] for b in inv["bots"]] == ["erlich"]


def test_equipment_detail_carries_composition_and_history_diffs(tmp_path):
    root = _root(tmp_path)
    _seed(root)
    # a second scan: erlich gains a skill and drops a guardrail
    emit_batch(root, [
        _bot(f"bot:{FLEET}/erlich", skills=("dispatch", "pulse", "restart"),
             mcp=("github",), guardrails=(), scan="s2",
             mission="run the fleet"),
        _done("s2"),
    ])
    conn = connect(db_path(root))
    try:
        eq = bot_equipment(conn, f"bot:{FLEET}/erlich")
        assert bot_equipment(conn, f"bot:{FLEET}/nobody") is None
    finally:
        conn.close()
    assert eq["short"] == "erlich"
    assert eq["equipment"]["skills"] == ["dispatch", "pulse", "restart"]
    assert eq["equipment"]["guardrails"] == []
    assert eq["posture"]["permissions_mode"] == "plan"
    assert eq["org"]["mission"] == "run the fleet"
    assert eq["versions"] == 2
    assert len(eq["changes"]) == 1
    assert eq["changes"][0]["kind"] == "updated"
    assert eq["changes"][0]["occurred_at"]          # valid_from, never None
    changed = eq["changes"][0]["fields"]
    assert any("skills" in f for f in changed)
    assert any("guardrails" in f for f in changed)


def test_inventory_and_equipment_endpoints(tmp_path):
    from fastapi.testclient import TestClient
    from claudlobby.plane.view import create_app

    root = _root(tmp_path)
    _seed(root)
    client = TestClient(create_app(root, package=source_package()))
    inv = client.get("/api/inventory", params={"fleet": FLEET}).json()
    assert inv["state"] == "ok"
    assert inv["data"]["counts"]["bots"] == 2
    eq = client.get("/api/equipment",
                    params={"alias": f"bot:{FLEET}/erlich"}).json()
    assert eq["state"] == "ok"
    assert eq["data"]["equipment"]["mcp"] == ["github"]
    # absent ≠ empty: an unknown bot is a TYPED state with a remedy
    miss = client.get("/api/equipment",
                      params={"alias": f"bot:{FLEET}/nobody"}).json()
    assert miss["state"] == "idle"
    assert "plane registry --verify" in miss["remediation"]
    assert "host activate" not in miss["remediation"]
    assert "data" not in miss


def test_the_no_keyframe_hints_name_only_commands_the_parser_knows(tmp_path, capsys):
    import re
    import shlex

    import pytest
    from fastapi.testclient import TestClient

    from claudlobby.__main__ import main
    from claudlobby.plane.view import create_app

    root = _root(tmp_path)
    _seed(root)
    miss = TestClient(create_app(root, package=source_package())).get(
        "/api/equipment", params={"alias": f"bot:{FLEET}/nobody"}).json()
    bare = _root(tmp_path / "bare")          # a plane that recorded no fleet keyframe
    initialize_plane(bare)
    org = TestClient(create_app(bare, package=source_package())).get("/api/org").json()
    assert org["state"] == "idle"
    for where, hint in (("equipment", miss["remediation"]), ("org", org["remediation"])):
        commands = re.findall(r"`claudlobby ([^`]+)`", hint)
        assert commands, f"the {where} hint names no command"
        for command in commands:
            with pytest.raises(SystemExit) as exit_info:
                main([*shlex.split(command), "--help"])
            assert exit_info.value.code == 0, f"the {where} hint names `{command}`, which the parser refuses"
            capsys.readouterr()


def test_absent_db_is_typed_never_zero(tmp_path):
    from fastapi.testclient import TestClient
    from claudlobby.plane.view import create_app

    root = tmp_path / "empty-root"
    root.mkdir()
    body = TestClient(create_app(root, package=source_package())).get("/api/inventory").json()
    assert body["state"] == "absent"
    assert "data" not in body


def test_history_is_newest_first_with_timestamps(tmp_path):
    """Gauntlet SEV-2 fold: the history door aliases the instant as
    valid_from; every change carries it (not None) and the list is
    newest-first across >1 change."""
    root = _root(tmp_path)
    _seed(root)
    emit_batch(root, [_bot(f"bot:{FLEET}/erlich", skills=("dispatch",),
                           mcp=("github",), guardrails=("no-push-main",),
                           scan="s2", mission="run the fleet"), _done("s2")])
    emit_batch(root, [_bot(f"bot:{FLEET}/erlich", skills=("dispatch",),
                           mcp=("github",), guardrails=("no-push-main",),
                           model="sonnet", scan="s3", mission="run the fleet"),
                      _done("s3")])
    conn = connect(db_path(root))
    try:
        eq = bot_equipment(conn, f"bot:{FLEET}/erlich")
    finally:
        conn.close()
    assert [c["scan_id"] for c in eq["changes"]] == ["s3", "s2"]   # newest first
    assert all(c["occurred_at"] for c in eq["changes"])
    assert "model" in eq["changes"][0]["fields"]                   # s3: model
    assert any("skills" in f for f in eq["changes"][1]["fields"])  # s2: skills


def test_tombstone_transition_is_typed_not_a_field_storm(tmp_path):
    """Gauntlet SEV-3 fold: delete+recreate renders as typed deleted /
    recreated rows (mirroring recent_changes), never a 10-field diff, and
    `versions` counts live keyframes only."""
    root = _root(tmp_path)
    _seed(root)
    emit_batch(root, [
        {"event_type": "registry_snapshot", "emitter": "t", "fleet": FLEET,
         "payload": {"entity_type": "bot", "entity_alias": f"bot:{FLEET}/erlich",
                     "cause": "generate", "scan_id": "s2", "tombstone": True}},
        _done("s2")])
    emit_batch(root, [_bot(f"bot:{FLEET}/erlich", skills=("dispatch", "pulse"),
                           mcp=("github",), guardrails=("no-push-main",),
                           scan="s3", mission="run the fleet"), _done("s3")])
    conn = connect(db_path(root))
    try:
        eq = bot_equipment(conn, f"bot:{FLEET}/erlich")
    finally:
        conn.close()
    kinds = [c["kind"] for c in eq["changes"]]
    assert kinds == ["recreated", "deleted"]
    assert all(c["fields"] == [] for c in eq["changes"])
    assert eq["versions"] == 2                      # the tombstone row excluded


def test_overlay_shadowed_shared_item_is_not_in_use(tmp_path):
    """Gauntlet SEV-3 fold: library_search_dirs is overlay-first — when a
    fleet overlay carries the same (category, name), only the overlay is
    composed; the shared copy is marked shadowed with used_by=[] so the
    operator does not keep a dead file."""
    root = _root(tmp_path)
    _seed(root)
    ov = _lib("skills", "pulse")
    ov["payload"]["entity_alias"] = f"{FLEET}/skills/pulse"
    ov["payload"]["payload"]["source_tier"] = "fleet-overlay"   # closed enum
    emit_batch(root, [ov, _done("s1b")])
    conn = connect(db_path(root))
    try:
        inv = fleet_inventory(conn, FLEET)
    finally:
        conn.close()
    rows = {r["alias"]: r for r in inv["library"]}
    assert rows[f"{FLEET}/skills/pulse"]["used_by"] == ["dinesh", "erlich"]
    assert rows["shared/skills/pulse"]["shadowed"] is True
    assert rows["shared/skills/pulse"]["used_by"] == []


def test_cross_fleet_short_name_collision_is_qualified(tmp_path):
    """Gauntlet SEV-5 fold, widened by U (#1467): an all-fleets read labels
    EVERY bot fleet/name — twins (the #526 class, an `erlich` on each fleet)
    by construction, and a unique `dinesh` too, so a bare name never has to
    be read as "unique or un-fleeted?". A single-fleet read keeps bare
    names (pinned above)."""
    root = _root(tmp_path)
    _seed(root)
    twin = _bot("bot:g/erlich", skills=("dispatch",), scan="t1")
    twin["fleet"] = "g"
    emit_batch(root, [twin, {**_done("t1"), "fleet": "g"}])
    conn = connect(db_path(root))
    try:
        inv = fleet_inventory(conn, None)          # all fleets
    finally:
        conn.close()
    shorts = sorted(b["short"] for b in inv["bots"])
    assert shorts == ["f/dinesh", "f/erlich", "g/erlich"]
    lib = {(r["category"], r["name"]): r["used_by"] for r in inv["library"]}
    assert lib[("skills", "dispatch")] == ["f/erlich", "g/erlich"]


def _merged(project, branch, *, at, fleet=FLEET, task_id="task-1", emitter="claudlobby.tasks.v1", **other):
    return {"event_type": "system", "emitter": emitter, "fleet": fleet, "occurred_at": at,
            "payload": {"event": "project_merged", "subject_kind": "actor", "subject": f"bot:{fleet}/erlich",
                        "data": {"project": project, "branch": branch, "task_id": task_id, **other}}}


def _last(root, fleet=FLEET):
    conn = connect(db_path(root))
    try:
        return {row["alias"]: row["merged_last"] for row in fleet_inventory(conn, fleet)["projects"]}
    finally:
        conn.close()


def test_a_project_tells_the_last_merge_its_own_team_made(tmp_path):
    root = _root(tmp_path)
    _seed(root)
    other = {**_proj("surfaces", "The same one", "t1"), "fleet": "g"}
    other["payload"]["entity_alias"] = "g/surfaces"
    emit_batch(root, [_proj("quiet", "Nothing yet"), _done(), other, {**_done("t1"), "fleet": "g"}])
    assert _last(root) == {"f/surfaces": None, "f/quiet": None}
    emit_batch(root, [
        _merged("surfaces", "task/first", at="2026-12-01T10:00:00+00:00"),
        _merged("surfaces", "task/second", at="2026-12-02T10:00:00+00:00", task_id="task-2"),
        _merged("surfaces", "task/theirs", at="2026-12-03T10:00:00+00:00", fleet="g"),
        _merged("surfaces", "task/not-one", at="2026-12-04T10:00:00+00:00", emitter="somebody.else"),
    ])
    mine = {"at": "2026-12-02T10:00:00+00:00", "branch": "task/second", "task_id": "task-2", "task_title": None}
    assert _last(root) == {"f/surfaces": mine, "f/quiet": None}
    everyone = _last(root, None)
    assert everyone["f/surfaces"] == mine and everyone["g/surfaces"]["branch"] == "task/theirs"


def test_no_older_merge_passes_for_the_last_when_the_newest_cannot_be_read(tmp_path):
    root = _root(tmp_path)
    _seed(root)
    emit_batch(root, [_proj("quiet", "Quiet"), _done(), _merged("surfaces", "task/first", at="2026-12-01T10:00:00+00:00"),
                      _merged("quiet", "task/quiet", at="2026-12-01T11:00:00+00:00"),
                      _merged("surfaces", None, at="2026-12-02T10:00:00+00:00")])
    told = _last(root)
    assert told["f/surfaces"] is None and told["f/quiet"]["branch"] == "task/quiet"
    # One that doesn't say which project it was may be about any of them.
    emit_batch(root, [_merged(None, "task/which", at="2026-12-03T10:00:00+00:00")])
    assert _last(root) == {"f/surfaces": None, "f/quiet": None}
    emit_batch(root, [_merged("surfaces", "task/again", at="2026-12-04T10:00:00+00:00")])
    told = _last(root)
    assert told["f/surfaces"]["branch"] == "task/again" and told["f/quiet"] is None


def test_the_record_of_a_merge_is_never_removed_for_its_age():
    assert "project_merged" not in PRUNABLE_SYSTEM_EVENTS
