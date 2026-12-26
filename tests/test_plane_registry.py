"""Phase 2b battery: the registry lane — contracts, ingest semantics, the
generate-time emitter, and the F11 scan matrix.

The load-bearing laws pinned here: the HASH GATE (unchanged state writes
nothing; deterministic assembly is what makes that true), IDENTITY
CONFIRMATION (Phase 1's loop closes — observed entities stop being
provisional, and a bot confirms instance AND actor), TOMBSTONE HONESTY
(F11: only a complete enumeration may tombstone; scope is what THIS scan is
authoritative for — another fleet's bots are never "missing"), and
DORMANCY (an unarmed fleet emits nothing).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from tests.plane_setup import initialize_plane

import pytest

from claudlobby.config import load_fleet
from tests.package_fixtures import source_package
from tests.test_config_staging import staging_case  # noqa: F401
from claudlobby.paths import Paths
from claudlobby.plane.contracts import (
    BotPayload,
    ContractViolation,
    FleetPayload,
    validate_request,
)
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.inventory import crews
from claudlobby.plane.registry_read import shown_fleet_names
from claudlobby.plane.registry_emit import bot_payload, fleet_payload, run_generate_scan


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch, _isolate_claudlobby_root):
    """The cascade reads HOME's ~/.env (host tier) — redirect it so the
    operator's real host env can never arm or disarm a test; and clear the
    process-level knobs so ambient shells cannot either."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PLANE_EMIT_ENABLED", raising=False)


def _fleet_root(tmp_path: Path, *, armed: bool = True,
                workers: str = "[worker-1]",
                worker_stanza: bool = True) -> Path:
    root = tmp_path / "claudlobby"
    root.mkdir(exist_ok=True)
    # PRODUCTION-SHAPED arming (gauntlet r1: the shipped check read a tier
    # the estate does not use and every test passed anyway): the REAL
    # claudlobby/_runtime_scripts/env-tiers.sh resolver + a root-tier .env — exactly the estate's
    # arming surface.
    # Opt-OUT since the defaults flip (chunk N): the scan runs unless a tier
    # says exactly 0. `armed=False` therefore writes the OFF value rather than
    # nothing — absence is now the ON case and has its own pin below.
    (root / ".env").write_text(
        "PLANE_EMIT_ENABLED=%s\n" % ("1" if armed else "0"))
    worker = ("\n    worker-1:\n"
              "      expertise: [software-engineering]\n"
              "      reports_to: lead\n") if worker_stanza else "\n"
    env = "env: {}"   # arming rides the .env TIER, never this
    (root / "fleet.yaml").write_text(
        "fleet:\n"
        "  manager: lead\n"
        "  name: test-fleet\n"
        "  service_prefix: com.test\n"
        "  defaults:\n"
        "    model: opus\n"
        f"    {env}\n"
        "  teams:\n"
        f"    eng: {{manager: lead, workers: {workers}}}\n"
        "  bots:\n"
        "    lead:\n"
        "      expertise: [orchestration]" + worker)
    if not (root / "library").is_dir():
        (root / "library" / "expertise").mkdir(parents=True)
        (root / "library" / "expertise" / "orchestration.md").write_text(
            "---\ntitle: O\n---\n# O\n")
        (root / "library" / "skills" / "probe").mkdir(parents=True)
        (root / "library" / "skills" / "probe" / "SKILL.md").write_text("body")
    (root / "state" / "plane").mkdir(parents=True, exist_ok=True)
    (root / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    return root


def bot_stub(alias: str) -> dict:
    return {"alias": alias, "account": "default", "service": "com.x.z",
            "model": "opus", "posture": {"permissions_mode": "acceptEdits"},
            "composed_hashes": {}, "declared_hash": "dh",
            "schema_version": "1"}


def _db(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(root / "state" / "plane" / "plane.db")
    conn.row_factory = sqlite3.Row
    return conn


def _scan(root: Path, *, scratch_plane_env, package=None, initialize=True, require_commit=False):
    fleet, _ = load_fleet(root / "fleet.yaml")
    env = scratch_plane_env(root, initialize=initialize)
    with pytest.MonkeyPatch.context() as patch:
        for key, value in env.items():
            patch.setenv(key, value)
        return run_generate_scan(Paths(root=root, package=package or source_package()), fleet,
                                 require_commit=require_commit)


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------

def test_snapshot_payload_validated_per_entity_type():
    with pytest.raises(ContractViolation):
        validate_request({
            "event_type": "registry_snapshot", "emitter": "t", "fleet": "f",
            "payload": {"entity_type": "bot", "entity_alias": "bot:f/x",
                        "cause": "generate", "scan_id": "s",
                        "payload": {"alias": "bot:f/x"}}})  # missing required


def test_tombstone_carries_no_payload_and_vice_versa():
    with pytest.raises(ContractViolation):
        validate_request({
            "event_type": "registry_snapshot", "emitter": "t", "fleet": "f",
            "payload": {"entity_type": "fleet", "entity_alias": "f",
                        "tombstone": True, "payload": {"x": 1},
                        "cause": "generate", "scan_id": "s"}})
    with pytest.raises(ContractViolation):
        validate_request({
            "event_type": "registry_snapshot", "emitter": "t", "fleet": "f",
            "payload": {"entity_type": "fleet", "entity_alias": "f",
                        "cause": "generate", "scan_id": "s"}})


def test_scan_completed_requires_scan_id():
    """Round-3 F11: a completion that cannot join its tombstones validates
    nothing."""
    with pytest.raises(ContractViolation):
        validate_request({
            "event_type": "declaration", "emitter": "t", "fleet": "f",
            "payload": {"event": "scan_completed", "subject_kind": "host",
                        "subject": "h", "complete": True}})


# ---------------------------------------------------------------------------
# Ingest semantics
# ---------------------------------------------------------------------------

def test_hash_gate_suppresses_unchanged_and_chains_changed(tmp_path):
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    snap = {"event_type": "registry_snapshot", "emitter": "t",
            "fleet": "test-fleet",
            "payload": {"entity_type": "project",
                        "entity_alias": "test-fleet/huntress",
                        "payload": {"key": "huntress", "title": "H",
                                    "repos": [], "tier": "review",
                                    "validation_hash": "vh",
                                    "declared_hash": "dh",
                                    "schema_version": "1"},
                        "cause": "generate", "scan_id": "s1"}}
    assert [o.status for o in emit_batch(root, [snap])] == ["committed"]
    assert [o.status for o in emit_batch(root, [dict(snap)])] == ["duplicate"]
    changed = json.loads(json.dumps(snap))
    changed["payload"]["payload"]["tier"] = "human"
    changed["payload"]["scan_id"] = "s2"
    assert [o.status for o in emit_batch(root, [changed])] == ["committed"]
    conn = _db(root)
    assert conn.execute(
        "SELECT COUNT(*) FROM registry_snapshots").fetchone()[0] == 2
    conn.close()


def test_observation_confirms_instance_and_actor(tmp_path, *, scratch_plane_env):
    """Phase 1's identity loop closes: a bot snapshot flips BOTH the
    instance and the logical actor to provisional=0 (§18)."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    # a door mints the actor lazily first (provisional=1)
    emit_batch(root, [{
        "event_type": "communication", "emitter": "t", "fleet": "test-fleet",
        "payload": {"msg_id": "msg_" + "a" * 32,
                    "sender": "bot:test-fleet/lead",
                    "recipient": "bot:test-fleet/worker-1",
                    "message_class": "chat", "body": "x"}}])
    conn = _db(root)
    assert conn.execute(
        "SELECT provisional FROM identity_registry WHERE kind='actor'"
        " AND alias='bot:test-fleet/lead'").fetchone()[0] == 1
    conn.close()
    assert _scan(root, scratch_plane_env=scratch_plane_env)["complete"] is True
    conn = _db(root)
    rows = dict(conn.execute(
        "SELECT kind, provisional FROM identity_registry"
        " WHERE alias='bot:test-fleet/lead'").fetchall())
    conn.close()
    assert rows == {"actor": 0, "bot_instance": 0}


# ---------------------------------------------------------------------------
# The generate scan + F11 matrix
# ---------------------------------------------------------------------------

def test_unchanged_rescan_suppresses_every_keyframe(tmp_path, *, scratch_plane_env):
    """Determinism is what the hash gate rides on: an unchanged estate
    re-scanned writes NO keyframes (only the scan_completed declaration)."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    assert not (root / "state" / "host-uid").exists()
    with closing(_db(root)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0] == 0
    s1 = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s1["complete"] is True and s1["outcomes"].get("duplicate") is None
    assert (root / "state" / "host-uid").is_file()
    s2 = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s2["outcomes"]["duplicate"] == s2["entities"]
    assert s2["outcomes"]["committed"] == 1          # scan_completed only


def test_vault_rev_refuses_the_enclosing_framework_repo(tmp_path):
    """Live estate catch: a host whose local/ has no .git let git -C walk
    up to the CLAUDLOBBY checkout — every vault_rev recorded was the
    framework's HEAD (wrong provenance, plausible sha; revision_seen
    fired per root pull, not per vault commit). Authority test: the
    answering toplevel must not be the framework root. An honest None
    beats a plausible-wrong rev."""
    from claudlobby.plane.registry_emit import _vault_rev

    class P:
        pass

    def _git(cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                       check=True,
                       env={**__import__("os").environ,
                            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                            "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t"})

    # shape 1: framework repo encloses a plain (no-.git) fleet dir — the
    # walk-up reaches claudlobby itself: must be None, never its HEAD
    root = tmp_path / "claudlobby"
    fd = root / "local" / "f"
    fd.mkdir(parents=True)
    _git(root, "init", "-q")
    (root / "x").write_text("x")
    _git(root, "add", "."); _git(root, "commit", "-qm", "framework")
    p = P(); p.root = root; p.fleet_dir = fd
    assert _vault_rev(p) is None
    # shape 2: local/ is its OWN repo (the vault) — the walk-up is
    # load-bearing and the vault's sha comes back, not the framework's
    _git(root / "local", "init", "-q")
    (root / "local" / "y").write_text("y")
    _git(root / "local", "add", "."); _git(root / "local", "commit",
                                           "-qm", "vault")
    rev = _vault_rev(p)
    assert rev is not None
    framework_rev = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True).stdout.strip()
    assert rev != framework_rev


def test_vault_armed_scan_completes_and_names_the_vault(tmp_path,
                                                        monkeypatch, *, scratch_plane_env):
    """Post-merge live catch: the chunk-B extraction left a dangling `vp`
    in run_generate_scan's revision_seen block — NameError on every
    VAULT-ARMED fleet's scan, invisible here because every fixture was
    vaultless. This pin arms the vault branch (stubbed payload + rev, the
    cheap seam) and asserts the scan completes and the declaration names
    the vault's alias from the assembly."""
    from claudlobby.plane import registry_emit as re_mod
    monkeypatch.setattr(
        re_mod, "vault_payload",
        lambda paths, fleet: {"alias": "vault:local/home",
                              "role": "primary", "mount_path": "/v",
                              "remote": "git@example:none",
                              "compat": {"floor": "1"},
                              "carries_fleets": True,
                              "gitignore_safe": True,
                              "schema_version": "1"})
    monkeypatch.setattr(re_mod, "_vault_rev", lambda paths: "rev-abc123")
    root = _fleet_root(tmp_path)
    s = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s is not None and s["complete"] is True
    conn = _db(root)
    decl = conn.execute(
        "SELECT subject_alias, detail FROM events WHERE kind='declaration'"
        " AND event='revision_seen'").fetchall()
    conn.close()
    assert len(decl) == 1
    assert decl[0]["subject_alias"] == "vault:local/home"
    assert "rev-abc123" in decl[0]["detail"]


def test_cli_verify_door_matches_a_fresh_scan(tmp_path, *, scratch_plane_env):
    """r3 BLOCKER: the shipping --verify door derived the host uid at the
    WRONG PATH (minting a fresh identity that matched no row), so a
    healthy just-scanned estate reported 100% phantom drift at rc 1 — and
    left a stray uid file behind, a write from a read door. The chunk's
    own test certified the API directly while the door was dead (the
    rehearse-env-cascade lesson). This pin drives THE DOOR."""
    import subprocess
    import sys
    root = _fleet_root(tmp_path)
    from claudlobby.resources import get_resources
    _scan(root, scratch_plane_env=scratch_plane_env, package=get_resources())
    r = subprocess.run(
        [sys.executable, "-m", "claudlobby", "--root", str(root),
         "plane", "registry", "--verify"],
        capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "authored configuration matches the recorded Plane projection" in r.stdout
    assert not (root / "host-uid").exists()   # read doors leave no writes
    structured = subprocess.run(
        [sys.executable, "-m", "claudlobby", "--root", str(root),
         "plane", "registry", "--verify", "--json"],
        capture_output=True, text=True, timeout=120)
    body = json.loads(structured.stdout)
    assert structured.returncode == 0 and structured.stderr == ""
    assert body["data"]["comparison"] == "authored_config_vs_recorded_plane_projection"
    assert body["data"]["proves_activation_or_runtime"] is False


def test_cli_verify_incomplete_authored_enumeration_never_claims_match(
        tmp_path, scratch_plane_env, monkeypatch):
    from types import SimpleNamespace
    from claudlobby.command_result import CommandFailure
    from claudlobby.commands.plane_registry import dispatch
    from claudlobby.plane import registry_emit
    from claudlobby.resources import get_resources

    root = _fleet_root(tmp_path)
    _scan(root, scratch_plane_env=scratch_plane_env, package=get_resources())
    original = registry_emit.assemble_entities
    def incomplete(*args):
        rows, _ = original(*args)
        return rows, False
    monkeypatch.setattr(registry_emit, "assemble_entities", incomplete)
    args = SimpleNamespace(root=root, fleet=None, seed=False, verify=True,
                           history=None, changes=None, show=None, type=None,
                           scope_fleet=None, json=True)
    with pytest.raises(CommandFailure) as refused:
        dispatch(args)
    assert refused.value.error.code == "conflict"
    assert refused.value.data["enumeration_complete"] is False
    assert refused.value.data["comparison"] == "authored_config_vs_recorded_plane_projection"


def test_emitter_re_tombstones_after_a_crashed_scan(tmp_path, *, scratch_plane_env):
    """Chunk-B gauntlet SEV-1, the EMITTER half (probed): the diff's old
    latest-row-is-a-tombstone skip keyed on existence, so a crashed scan's
    invalid tombstone suppressed every later valid deletion. The diff now
    asks the reader's question (still current?) and re-tombstones."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    _scan(root, scratch_plane_env=scratch_plane_env)
    # a crashed scan's leftovers: a tombstone with NO completion
    emit_batch(root, [{
        "event_type": "registry_snapshot", "emitter": "t",
        "fleet": "test-fleet",
        "payload": {"entity_type": "bot",
                    "entity_alias": "bot:test-fleet/worker-1",
                    "cause": "generate", "scan_id": "crashed-scan",
                    "tombstone": True}}])
    # roster removal + a REAL complete scan: deletion must finally land
    root2 = _fleet_root(tmp_path, workers="[]", worker_stanza=False)
    s = _scan(root2, scratch_plane_env=scratch_plane_env)
    assert s["complete"] is True
    assert s["tombstoned"] == 1        # re-tombstoned despite the leftover
    from claudlobby.plane import registry_read as rr
    conn = _db(root)
    aliases = [r["entity_alias"] for r in rr.current_entities(conn)]
    conn.close()
    assert "bot:test-fleet/worker-1" not in aliases


def test_roster_removal_tombstones_in_scope_only(tmp_path, *, scratch_plane_env):
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    _scan(root, scratch_plane_env=scratch_plane_env)
    # ANOTHER fleet's bot exists in the db (out of scope for this scan)
    emit_batch(root, [{
        "event_type": "registry_snapshot", "emitter": "t", "fleet": "other",
        "payload": {"entity_type": "bot", "entity_alias": "bot:other/zed",
                    "payload": bot_stub("bot:other/zed"),
                    "cause": "generate", "scan_id": "sx"}}])
    # remove worker-1 from the roster
    root2 = _fleet_root(tmp_path, workers="[]", worker_stanza=False)
    s = _scan(root2, scratch_plane_env=scratch_plane_env)
    assert s["tombstoned"] == 1
    conn = _db(root)
    stones = [r["entity_alias"] for r in conn.execute(
        "SELECT entity_alias FROM registry_snapshots WHERE tombstone=1")]
    conn.close()
    assert stones == ["bot:test-fleet/worker-1"]     # NEVER bot:other/zed


def test_incomplete_enumeration_never_tombstones(tmp_path, monkeypatch, *, scratch_plane_env):
    """F11: a partial scan must not read absence into deletion — an
    unreadable library item marks the scan incomplete, and an incomplete
    scan emits ZERO tombstones (its scan_completed says complete=false)."""
    from claudlobby.plane import registry_emit

    root = _fleet_root(tmp_path)
    _scan(root, scratch_plane_env=scratch_plane_env)
    root2 = _fleet_root(tmp_path, workers="[]", worker_stanza=False)
    monkeypatch.setattr(registry_emit, "library_items",
                        lambda *a, **k: ([], 3))     # 3 items unreadable
    s = _scan(root2, scratch_plane_env=scratch_plane_env)
    assert s["complete"] is False
    assert s["tombstoned"] == 0
    conn = _db(root)
    stones = conn.execute(
        "SELECT COUNT(*) FROM registry_snapshots WHERE tombstone=1"
    ).fetchone()[0]
    complete_flags = [r[0] for r in conn.execute(
        "SELECT json_extract(detail, '$.complete') FROM events"
        " WHERE kind='declaration' AND event='scan_completed'"
        " ORDER BY ingest_seq")]
    conn.close()
    assert stones == 0
    assert complete_flags[-1] == 0                   # the incomplete scan says so


def test_empty_but_complete_scan_tombstones_everything_in_scope(
    tmp_path, monkeypatch, *, scratch_plane_env
):
    """F11's fourth arm: an empty COMPLETE enumeration deletes its scope.

    Fleet admission requires a registered manager. Keep that config valid and
    control the enumeration result, the boundary the tombstone diff consumes.
    """
    from claudlobby.plane import registry_emit

    root = _fleet_root(tmp_path)
    _scan(root, scratch_plane_env=scratch_plane_env)
    conn = _db(root)
    prior = {(r["entity_type"], r["entity_alias"]) for r in conn.execute(
        "SELECT DISTINCT entity_type, entity_alias FROM registry_snapshots")}
    conn.close()
    assert {("bot", "bot:test-fleet/lead"),
            ("bot", "bot:test-fleet/worker-1")} <= prior
    monkeypatch.setattr(registry_emit, "assemble_entities", lambda *a: ([], True))
    s = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s["complete"] is True
    conn = _db(root)
    stones = {(r["entity_type"], r["entity_alias"]) for r in conn.execute(
        "SELECT entity_type, entity_alias FROM registry_snapshots WHERE tombstone=1")}
    conn.close()
    assert stones == prior


def test_a_tier_that_says_zero_emits_nothing(tmp_path, *, scratch_plane_env):
    """The opt-OUT half: PLANE_EMIT_ENABLED=0 -> None, zero db."""
    root = _fleet_root(tmp_path, armed=False)
    assert _scan(root, scratch_plane_env=scratch_plane_env, initialize=False) is None
    assert not (root / "state" / "plane" / "plane.db").exists()


def test_an_explicit_zero_beats_an_unreachable_resolver(tmp_path,
                                                        monkeypatch, caplog, *, scratch_plane_env):
    """The fold's F3. Failing OPEN is right for a resolver that cannot say
    which tier set a flag — under an on-by-default rule the alternative is
    silently dropping the keyframes every later reader joins against. It is
    NOT right when we can read the answer: the CLI already loaded the fleet's
    .env into os.environ, so an operator who wrote PLANE_EMIT_ENABLED=0 has
    said so, and scanning over it is ignoring an instruction in hand rather
    than recovering from a failure.

    Only an exact 0 does this — an unset value still scans, which keeps the
    failure falling in the on-by-default direction."""
    import claudlobby.env_tiers as et

    root = _fleet_root(tmp_path, armed=False)
    (root / ".env").unlink()          # the tier is gone; the process env is not
    monkeypatch.setenv("PLANE_EMIT_ENABLED", "0")

    def boom(*a, **k):
        raise et.ResolverUnavailable("no resolver")

    monkeypatch.setattr(et, "resolve", boom)
    with caplog.at_level(logging.INFO):
        assert _scan(root, scratch_plane_env=scratch_plane_env, initialize=False) is None
    assert not (root / "state" / "plane" / "plane.db").exists()
    assert "PLANE_EMIT_ENABLED=0" in caplog.text
    caplog.clear()
    # ...and with nothing set at all, the same failure still SCANS.
    monkeypatch.delenv("PLANE_EMIT_ENABLED")
    assert _scan(root, scratch_plane_env=scratch_plane_env) is not None


def test_a_fleet_with_no_flag_at_all_SCANS(tmp_path, *, scratch_plane_env):
    """The defaults flip itself (chunk N). A keyframe of what the fleet IS is
    what every later metric sample joins to, so a plane whose registry lane
    never ran renders an estate of unnamed uids — which is what the whole
    estate looked like while this shipped dormant. Absence is ON."""
    root = _fleet_root(tmp_path)
    (root / ".env").unlink()
    s = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s is not None and s["entities"] > 0


def test_assembly_is_deterministic(tmp_path):
    from claudlobby.plane.canonical import canonical_hash

    root = _fleet_root(tmp_path)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    a = bot_payload(paths, fleet, fleet.bots["lead"], "v1")
    b = bot_payload(paths, fleet, fleet.bots["lead"], "v1")
    assert canonical_hash(a) == canonical_hash(b)


def test_bot_payload_names_the_agent_cli_only_when_it_says_something(tmp_path):
    """#2145: a claude bot's keyframe has no `agent_cli` key and its declared_hash is
    the one computed without it (the shape every daemon accepts, #1724); a
    non-claude bot carries the key and hashes differently."""
    from dataclasses import replace

    from claudlobby.plane.canonical import canonical_hash

    root = _fleet_root(tmp_path)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    bot = fleet.bots["lead"]
    claude = bot_payload(paths, fleet, bot, "v1")
    assert "agent_cli" not in claude
    assert claude["declared_hash"] == canonical_hash(
        {"org": claude["org"], "equipment": claude["equipment"], "posture": claude["posture"],
         "model": claude["model"], "effort": bot.effort})
    codex = bot_payload(paths, fleet, replace(bot, agent_cli="codex"), "v1")
    assert codex["agent_cli"] == "codex"
    assert codex["declared_hash"] != claude["declared_hash"]


def test_a_shown_name_is_recorded_only_when_set(tmp_path, *, scratch_plane_env):
    """A team without one keeps the keyframe an older daemon accepts."""
    root = _fleet_root(tmp_path)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    assert "display_name" not in fleet_payload(paths, fleet, "v1")
    manifest = root / "fleet.yaml"
    manifest.write_text(manifest.read_text().replace("fleet:\n", "fleet:\n  display_name: Büro 🏢\n", 1))
    fleet, _ = load_fleet(manifest)
    fleet.bots["lead"].display_name = "Zoë"
    payload = fleet_payload(paths, fleet, "v1")
    assert payload["display_name"] == "Büro 🏢"
    FleetPayload.model_validate(payload)
    assert "made_from" not in bot_payload(paths, fleet, fleet.bots["lead"], "v1")
    fleet.bots["lead"].made_from = "cast.kay"
    payload = bot_payload(paths, fleet, fleet.bots["lead"], "v1")
    assert (payload["display_name"], payload["made_from"]) == ("Zoë", "cast.kay")
    BotPayload.model_validate(payload)
    _scan(root, scratch_plane_env=scratch_plane_env)
    assert shown_fleet_names(_db(root)) == {"test-fleet": "Büro 🏢"}
    manifest.write_text(manifest.read_text().replace("  display_name: Büro 🏢\n", ""))
    _scan(root, scratch_plane_env=scratch_plane_env)
    assert shown_fleet_names(_db(root)) == {"test-fleet": None}


def test_a_crew_is_the_bots_on_record_now(tmp_path, *, scratch_plane_env):
    root = _fleet_root(tmp_path)
    manifest = root / "fleet.yaml"
    whole = manifest.read_text()

    def crew(text):
        manifest.write_text(text)
        _scan(root, scratch_plane_env=scratch_plane_env)
        return [(it["bot"], it["display_name"], it["made_from"]) for it in crews(_db(root))["test-fleet"]]

    named = whole.replace("    worker-1:\n", "    worker-1:\n      display_name: Zoë\n      made_from: cast.ivo\n")
    assert crew(named) == [("lead", None, None), ("worker-1", "Zoë", "cast.ivo")]
    gone = whole.split("    worker-1:\n")[0].replace("workers: [worker-1]", "workers: []")
    assert crew(gone) == [("lead", None, None)]
    assert crew(named.replace("ivo", "jo").replace("      display_name: Zoë\n", "")) == [
        ("lead", None, None), ("worker-1", None, "cast.jo")]


def test_scan_completed_names_scope_and_counts(tmp_path, *, scratch_plane_env):
    root = _fleet_root(tmp_path)
    _scan(root, scratch_plane_env=scratch_plane_env)
    conn = _db(root)
    row = conn.execute(
        "SELECT json_extract(detail,'$.scope'),"
        " json_extract(detail,'$.counts.bot'),"
        " json_extract(detail,'$.scan_id')"
        " FROM events WHERE kind='declaration' AND event='scan_completed'"
    ).fetchone()
    conn.close()
    assert row[0] == "host+shared+fleet:test-fleet"
    assert row[1] == 2
    assert row[2]                                     # joinable to tombstones


# ---------------------------------------------------------------------------
# Gauntlet round-1 pins (three-reviewer synthesis)
# ---------------------------------------------------------------------------

def test_defaults_env_tier_does_not_arm(tmp_path, *, scratch_plane_env):
    """THE round-1 blocker: the shipped check read fleet.defaults['env'] —
    a tier the estate does not use — so the feature was dead in production
    while every test passed. Arming resolves ONLY through the runtime's
    .env tier cascade; the dead tier is regression-locked here."""
    root = _fleet_root(tmp_path, armed=False)       # .env tier says 0
    text = (root / "fleet.yaml").read_text().replace(
        "    env: {}", '    env: {PLANE_EMIT_ENABLED: "1"}')
    (root / "fleet.yaml").write_text(text)
    # Still None: the defaults tier cannot arm, and post-flip it cannot
    # DISARM either — only the .env tier is consulted, which here says 0.
    assert _scan(root, scratch_plane_env=scratch_plane_env, initialize=False) is None                       # defaults.env ≠ the tier


def test_vaultless_fleet_never_tombstones_a_vault(tmp_path, *, scratch_plane_env):
    """Both probing reviewers, live on the 3-fleet estate: vault
    enumeration is fleet-binding-dependent, so a vaultless fleet's COMPLETE
    scan must never tombstone another fleet's vault (the ping-pong)."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    emit_batch(root, [{
        "event_type": "registry_snapshot", "emitter": "t", "fleet": "other",
        "payload": {"entity_type": "vault", "entity_alias": "shared-vault",
                    "payload": {"alias": "shared-vault", "role": "primary",
                                "mount_path": "/v", "remote": "",
                                "compat": {"floor": "0.3.0"},
                                "carries_fleets": True,
                                "gitignore_safe": True,
                                "schema_version": "1"},
                    "cause": "generate", "scan_id": "sv"}}])
    s = _scan(root, scratch_plane_env=scratch_plane_env)                                  # this fleet has no vault
    assert s["complete"] is True
    conn = _db(root)
    stones = conn.execute(
        "SELECT COUNT(*) FROM registry_snapshots"
        " WHERE tombstone=1 AND entity_type='vault'").fetchone()[0]
    conn.close()
    assert stones == 0


def test_vault_rev_only_change_is_suppressed(tmp_path):
    """Cleanup-measured: the vault commits daily and generate runs daily —
    a rev inside the hashed bytes turned every commit into a full keyframe
    set. The gate hashes the payload MINUS vault_rev; provenance rides
    revision_seen."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    base = {"event_type": "registry_snapshot", "emitter": "t",
            "fleet": "test-fleet",
            "payload": {"entity_type": "fleet", "entity_alias": "revfleet",
                        "payload": {"alias": "revfleet",
                                    "service_prefix": "com.r",
                                    "manager": "m", "roster": [],
                                    "defaults_summary": {
                                        "model": "opus", "account": "d",
                                        "list_tier_hashes": {}},
                                    "vault_binding": {"vault_uid": None,
                                                      "path": ""},
                                    "declared_hash": "dh",
                                    "vault_rev": "aaa1111",
                                    "schema_version": "1"},
                        "cause": "generate", "scan_id": "s1",
                        "vault_rev": "aaa1111"}}
    assert [o.status for o in emit_batch(root, [base])] == ["committed"]
    bumped = json.loads(json.dumps(base))
    bumped["payload"]["payload"]["vault_rev"] = "bbb2222"
    bumped["payload"]["vault_rev"] = "bbb2222"
    assert [o.status for o in emit_batch(root, [bumped])] == ["duplicate"]


def test_tombstones_never_confirm_and_double_tombstone_suppresses(tmp_path):
    """Risk r1: a tombstone for a never-seen alias minted-and-confirmed a
    ghost; repeated tombstones each committed a row."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    stone = {"event_type": "registry_snapshot", "emitter": "t",
             "fleet": "test-fleet",
             "payload": {"entity_type": "bot",
                         "entity_alias": "bot:test-fleet/ghost",
                         "tombstone": True, "cause": "generate",
                         "scan_id": "sg"}}
    assert [o.status for o in emit_batch(root, [stone])] == ["committed"]
    conn = _db(root)
    prov = conn.execute(
        "SELECT provisional FROM identity_registry"
        " WHERE kind='bot_instance' AND alias='bot:test-fleet/ghost'"
    ).fetchone()[0]
    conn.close()
    assert prov == 1                                 # NEVER confirmed
    assert [o.status for o in emit_batch(
        root, [json.loads(json.dumps(stone))])] == ["duplicate"]


def test_compat_is_never_a_fabricated_verdict(tmp_path):
    """Cleanup r1: floor read a nonexistent attr (permanently 'unset') and
    ok was hardcoded True — a lie the hash gate would freeze forever."""
    from claudlobby.claudron_compat import COMPAT_FLOOR
    from claudlobby.plane.registry_emit import vault_payload

    root = _fleet_root(tmp_path)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".gitignore").write_text("runtime/\n.env\n")
    text = (root / "fleet.yaml").read_text().replace(
        "  defaults:",
        "  defaults:\n    claudron_vault_path: " + str(vault))
    (root / "fleet.yaml").write_text(text)
    fleet, _ = load_fleet(root / "fleet.yaml")
    vp = vault_payload(Paths(root=root, package=source_package()), fleet)
    assert vp is not None
    assert vp["compat"]["ok"] is None                # no probe ran = no verdict
    assert vp["compat"]["floor"] != "unset"
    assert vp["compat"]["floor"] in {
        c.default_order_release for c in COMPAT_FLOOR}


def test_declared_fleets_sees_the_nested_vault_layout(tmp_path):
    """Cleanup-measured [] on the live nested host: the walk is
    paths._iter_fleet_dirs, never a depth-1 glob."""
    from claudlobby.plane.registry_emit import host_payload

    root = _fleet_root(tmp_path)
    nested = root / "local" / "sys" / "deep-fleet"
    nested.mkdir(parents=True)
    (nested / "fleet.yaml").write_text("fleet:\n  name: deep-fleet\n")
    hp = host_payload(Paths(root=root, package=source_package()))
    assert "deep-fleet" in hp["declared_fleets"]


def test_float_in_project_raw_does_not_vaporize_the_scan(tmp_path):
    """Cleanup-measured: CANON_V1 refuses floats and one float in raw YAML
    aborted the WHOLE scan through the non-blocking hook — 'no registry
    ever'. _safe_hash degrades deterministically instead."""
    from claudlobby.plane.registry_emit import project_payload

    root = _fleet_root(tmp_path)
    fleet, _ = load_fleet(root / "fleet.yaml")

    class _Proj:
        key = "p"
        title = "P"
        repos: list = []
        mission_file = None
        validation = None
        raw = {"validation": {"threshold": 0.8}}
    p = project_payload(Paths(root=root, package=source_package()), fleet, _Proj(), None)
    assert p["validation_hash"].startswith("sha256:")


def test_unknown_metric_warns_but_commits(tmp_path, capsys):
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    out = emit_batch(root, [{
        "event_type": "metric_sample", "emitter": "t", "fleet": "test-fleet",
        "payload": {"subject_kind": "host", "subject": "h",
                    "metric": "made.up.metric", "value": 1}}])
    assert [o.status for o in out] == ["committed"]
    assert "unknown metric" in capsys.readouterr().err


def test_library_walk_discovers_integrations(tmp_path, *, scratch_plane_env):
    """Cleanup r1: the hand-list missed integrations (never keyframed,
    never tombstonable) and scanned a nonexistent voices dir — categories
    are DISCOVERED from the dirs that exist."""
    root = _fleet_root(tmp_path)
    integ = root / "library" / "integrations"
    integ.mkdir(parents=True)
    (integ / "github-app.md").write_text("# integration\n")
    _scan(root, scratch_plane_env=scratch_plane_env)
    conn = _db(root)
    aliases = [r["entity_alias"] for r in conn.execute(
        "SELECT entity_alias FROM registry_snapshots"
        " WHERE entity_type='library_item'")]
    conn.close()
    assert "shared/integrations/github-app" in aliases


def test_a_shipped_service_is_recorded_as_the_server_and_the_guide_in_its_folder(tmp_path):
    """The two names a bot's equipment uses (#3402): under any other a service in use would read as unused.
    A folder without a server has no server's row, and a fleet's own files keep theirs."""
    from claudlobby.plane.registry_emit import library_items

    fleet_dir = tmp_path / "local/own"
    for name in ("mcp/github.json", "integrations/mine.md"):
        (fleet_dir / "library" / name).parent.mkdir(parents=True)
        (fleet_dir / "library" / name).write_text("{}")
    items, skipped = library_items(Paths(root=tmp_path, fleet_dir=fleet_dir, package=source_package()), "own", None)
    held = dict(items)
    assert skipped == 0 and len(held) == len(items)
    assert {"shared/mcp/github", "shared/integrations/github", "shared/integrations/vercel",
            "own/mcp/github", "own/integrations/mine"} <= set(held)
    assert "shared/mcp/vercel" not in held and not [alias for alias in held if "/connectors/" in alias]
    assert (held["shared/mcp/github"]["category"], held["shared/mcp/github"]["source_tier"]) == ("mcp", "shared")
    assert held["own/mcp/github"]["source_tier"] == "fleet-overlay"


def test_library_walk_records_voices_and_skips_folder_instructions(tmp_path):
    """#2150: voices are a library folder now, so the discovered walk records
    each packaged voice. The folder's CLAUDE.md/AGENTS.md describe it and are
    never items (the package ships both, so this is a live case)."""
    from claudlobby.plane.registry_emit import library_items

    paths = Paths(root=tmp_path, package=source_package())
    assert (paths.base_voices / "CLAUDE.md").is_file()
    items, skipped = library_items(paths, "test-fleet", None)
    aliases = {alias for alias, _payload in items}
    assert skipped == 0
    assert "shared/voices/vito-corleone" in aliases
    assert not {"shared/voices/CLAUDE", "shared/voices/AGENTS"} & aliases
    assert {payload["category"] for alias, payload in items
            if alias.startswith("shared/voices/")} == {"voices"}


# ---------------------------------------------------------------------------
# Gauntlet round-2 pins
# ---------------------------------------------------------------------------

def test_floor_is_semver_max_never_lexical():
    """r2 consensus, probed on the LIVE floor: lexical max returned
    'unbuilt — demand-gated' (sorts after every digit) and the r1 pin only
    asserted membership — a pin passing on the wrong value. Exact
    correctness pinned: numeric-tuple max over semver-shaped entries."""
    import re as _re

    from claudlobby.claudron_compat import COMPAT_FLOOR
    from claudlobby.plane.registry_emit import vault_payload  # noqa: F401

    semver = [tuple(int(x) for x in c.default_order_release.split("."))
              for c in COMPAT_FLOOR
              if _re.fullmatch(r"\d+\.\d+\.\d+", c.default_order_release)]
    expected = ".".join(str(x) for x in max(semver)) if semver else "none"
    # assemble against a real vault dir to read the floor the payload ships
    import tempfile
    from claudlobby.config import load_fleet
    from tests.package_fixtures import source_package
    from claudlobby.paths import Paths as _P
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "claudlobby"
        root.mkdir()
        vault = Path(d) / "v"
        vault.mkdir()
        (root / "fleet.yaml").write_text(
            "fleet:\n  name: f\n  manager: b\n  service_prefix: com.f\n  defaults:\n"
            f"    claudron_vault_path: {vault}\n"
            "  bots:\n    b:\n      expertise: [x]\n")
        fleet, _ = load_fleet(root / "fleet.yaml")
        vp = __import__("claudlobby.plane.registry_emit",
                        fromlist=["vault_payload"]).vault_payload(
            _P(root=root, package=source_package()), fleet)
    assert vp["compat"]["floor"] == expected
    assert "demand" not in vp["compat"]["floor"]


def test_safe_hash_survives_mixed_keys_and_is_deterministic():
    """r2, probed: the r1 fallback's own sorted() raised TypeError on
    int/bool YAML keys (`on:`, `2026:`) — the vaporize re-created one level
    down; and a raw set repr is PYTHONHASHSEED-nondeterministic."""
    from claudlobby.plane.registry_emit import _safe_hash

    mixed = {True: "x", "a": 1, 2026: 0.5}
    h1 = _safe_hash(mixed)
    h2 = _safe_hash({2026: 0.5, "a": 1, True: "x"})
    assert h1 == h2 and h1.startswith("sha256:")
    s1 = _safe_hash({"caps": {"b", "a", "c"}})
    s2 = _safe_hash({"caps": {"c", "a", "b"}})
    assert s1 == s2


def test_fleet_with_its_own_vault_never_tombstones_a_siblings(tmp_path, *, scratch_plane_env):
    """r2, probed: scanned-ANY-vault scope let a vault-carrying fleet
    tombstone a sibling fleet's vault — the ping-pong one fleet over. Scope
    is the EXACT enumerated alias."""
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    myvault = tmp_path / "myvault"
    myvault.mkdir()
    text = (root / "fleet.yaml").read_text().replace(
        "  defaults:", "  defaults:\n    claudron_vault_path: " + str(myvault))
    (root / "fleet.yaml").write_text(text)
    emit_batch(root, [{
        "event_type": "registry_snapshot", "emitter": "t", "fleet": "other",
        "payload": {"entity_type": "vault", "entity_alias": "sibling-vault",
                    "payload": {"alias": "sibling-vault", "role": "primary",
                                "mount_path": "/sv", "remote": "",
                                "compat": {"floor": "0.3.0"},
                                "carries_fleets": True,
                                "gitignore_safe": True,
                                "schema_version": "1"},
                    "cause": "generate", "scan_id": "so"}}])
    s = _scan(root, scratch_plane_env=scratch_plane_env)                       # scans ITS OWN vault (myvault)
    assert s["complete"] is True
    conn = _db(root)
    stones = [r["entity_alias"] for r in conn.execute(
        "SELECT entity_alias FROM registry_snapshots"
        " WHERE tombstone=1 AND entity_type='vault'")]
    conn.close()
    assert stones == []                   # the sibling's vault stands


def test_lost_host_uid_skips_the_diff_loudly_never_a_false_clean(
    tmp_path, caplog, *, scratch_plane_env):
    """r2, probed: the 'read path' MINTED a fresh uid on absence, the
    filter dropped every row, and the scan reported a CLEAN zero. Now: the
    uid file is READ in the diff path. A new emitter host UID cannot silently
    re-parent the existing fleet: the scan warns about the skipped diff, then
    refuses at the identity binding, leaving the old row intact."""
    import logging

    root = _fleet_root(tmp_path)
    _scan(root, scratch_plane_env=scratch_plane_env)
    conn = _db(root)
    before = conn.execute(
        "SELECT uid, parent_uid FROM identity_registry WHERE kind='fleet' AND alias='test-fleet'"
    ).fetchone()
    conn.close()
    (root / "state" / "host-uid").unlink()
    root2 = _fleet_root(tmp_path, workers="[]", worker_stanza=False)
    with caplog.at_level(logging.WARNING, logger="claudlobby.plane.registry"):
        with pytest.raises(ValueError, match="conflicting parent for fleet identity"):
            _scan(root2, scratch_plane_env=scratch_plane_env)
    conn = _db(root)
    after = conn.execute(
        "SELECT uid, parent_uid FROM identity_registry WHERE kind='fleet' AND alias='test-fleet'"
    ).fetchone()
    tombstones = conn.execute("SELECT COUNT(*) FROM registry_snapshots WHERE tombstone=1").fetchone()[0]
    conn.close()
    assert tuple(after) == tuple(before)  # the old host still owns this fleet
    assert tombstones == 0
    assert any("host-uid" in r.message for r in caplog.records)


def test_unknown_metric_warns_once_per_process(tmp_path, capsys):
    root = _fleet_root(tmp_path)
    initialize_plane(root)
    for _ in range(3):
        emit_batch(root, [{
            "event_type": "metric_sample", "emitter": "t",
            "fleet": "test-fleet",
            "payload": {"subject_kind": "host", "subject": "h",
                        "metric": "dup.warn.metric", "value": 1}}])
    err = capsys.readouterr().err
    assert err.count("dup.warn.metric") <= 1


def test_revision_seen_never_mints_a_phantom_vault(tmp_path, monkeypatch, *, scratch_plane_env):
    """Retro round (probed): a truthy vault_rev with NO vault entity in the
    assembly is reachable (fleet_dir inside the vault repo, no declared
    binding) and the old "vault" fallback minted a provisional identity no
    snapshot could confirm, with the rev's provenance attached to a
    nonexistent entity forever. Gated now: no vault entity, no
    declaration — honest silence."""
    from claudlobby.plane import registry_emit as re_mod
    monkeypatch.setattr(re_mod, "vault_payload", lambda paths, fleet: None)
    monkeypatch.setattr(re_mod, "_vault_rev", lambda paths: "rev-phantom1")
    root = _fleet_root(tmp_path)
    s = _scan(root, scratch_plane_env=scratch_plane_env)
    assert s is not None and s["complete"] is True
    conn = _db(root)
    decl = conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind='declaration'"
        " AND event='revision_seen'").fetchone()[0]
    ghosts = conn.execute(
        "SELECT COUNT(*) FROM identity_registry WHERE kind='vault'"
        " AND alias='vault'").fetchone()[0]
    conn.close()
    assert decl == 0
    assert ghosts == 0


def test_keyframe_carries_effective_integrations_and_protocols(tmp_path):
    """#1405 gauntlet SEV-1: the keyframe recorded the DECLARED
    integrations/protocols, but the composer auto-pairs an integration for
    every MCP with a matching integrations/<name>.md and adds the available
    default protocols — so a keyframe of the declared lists read every
    auto-paired integration and default protocol as "unused" while composed
    into the bot. The keyframe now goes through the composer's own
    resolvers (one definition): equal to the effective sets, and a STRICT
    superset of the declared lists on this shape."""
    from claudlobby.composer import (
        resolve_effective_integrations, resolve_effective_protocols)
    from claudlobby.plane.registry_emit import bot_payload

    root = _fleet_root(tmp_path)
    # a worker with an MCP but NO declared integrations, and the pairing file
    (root / "library" / "mcp").mkdir(exist_ok=True)
    (root / "library" / "mcp" / "github.json").write_text(
        '{"command": "npx", "args": ["x"]}')
    (root / "library" / "integrations").mkdir(exist_ok=True)
    (root / "library" / "integrations" / "github.md").write_text(
        "---\ntitle: GH\n---\n# GH\n")
    fy = (root / "fleet.yaml").read_text().replace(
        "      reports_to: lead\n", "      reports_to: lead\n      mcp: [github]\n")
    (root / "fleet.yaml").write_text(fy)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    bot = fleet.bots["worker-1"]
    assert not bot.integrations                    # nothing DECLARED

    eq = bot_payload(paths, fleet, bot, None)["equipment"]
    eff_i = sorted(resolve_effective_integrations(bot, paths))
    eff_p = sorted(resolve_effective_protocols(
        bot, fleet, paths, is_manager=bot.bot_id in fleet.manager_bots()))
    assert eq["integrations"] == eff_i             # the composer's truth
    assert eq["protocols"] == eff_p
    assert "github" in eq["integrations"]          # auto-paired, undeclared
    assert set(eq["integrations"]) > set(bot.integrations)   # strict superset
    assert set(eq["protocols"]) >= set(bot.protocols)


@pytest.fixture
def activation_scan(tmp_path, monkeypatch):
    from claudlobby import env_tiers
    from claudlobby.plane import registry_emit as registry
    from claudlobby.plane import emit_api
    root = _fleet_root(tmp_path)
    fleet, _ = load_fleet(root / "fleet.yaml")
    paths = Paths(root=root, package=source_package())
    entities = [("host", registry.platform.node(), {}), ("fleet", fleet.name, {})]
    entities += [("bot", f"bot:{fleet.name}/{bot}", {}) for bot in fleet.bots]
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")
    monkeypatch.setattr(env_tiers, "resolve", lambda *a, **k: {})
    monkeypatch.setattr(registry, "_vault_rev", lambda *a: None)
    monkeypatch.setattr(registry, "assemble_entities", lambda *a: (entities, True))
    calls = []
    monkeypatch.setattr(emit_api, "emit_batch", lambda *a, **k: calls.append((a, k)))
    return registry, emit_api, env_tiers, paths, fleet, entities, calls


@pytest.mark.parametrize("stop", ["disabled", "process-opt-out", "incomplete", "empty", "prior-state"])
def test_activation_scan_refuses_before_any_emit(activation_scan, monkeypatch, stop):
    registry, _, _, paths, fleet, entities, calls = activation_scan
    if stop == "disabled":
        monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")
    elif stop == "process-opt-out":
        monkeypatch.setenv("PLANE_EMIT_ENABLED", "0")
    elif stop == "prior-state":
        (paths.root / "state/plane/plane.db").write_bytes(b"unreadable prior registry")
    else:
        monkeypatch.setattr(registry, "assemble_entities", lambda *a: (
            (entities, False) if stop == "incomplete" else ([], True)))
    # Activation asks the same question before its record (#2611): it can answer
    # then exactly the stops that read no recorded state.
    static = stop in ("disabled", "process-opt-out")
    assert (registry.activation_scan_refusal(paths, fleet) is not None) is static
    assert (registry.process_scan_refusal() is not None) is static
    with pytest.raises(registry.RegistryScanError) as caught:
        registry.run_generate_scan(paths, fleet, require_commit=True)
    assert not calls
    if stop == "prior-state":
        assert (paths.root / "state/plane/plane.db").read_bytes() == b"unreadable prior registry"
    else:
        assert not (paths.root / "state/plane/plane.db").exists()
    assert caught.value.summary["recording"] == "not_attempted"
    assert caught.value.summary["attempted_chunks"] == 0


@pytest.mark.parametrize("stop", ["opted-out", "unreachable"])
def test_a_level_refuses_the_scan_until_the_update_is_approved_and_never_after(activation_scan, monkeypatch, stop):
    """The scan runs from an approved update: a level changed since is the next update's (#3401)."""
    from types import SimpleNamespace
    from claudlobby import activation_identity
    registry, api, tiers, paths, fleet, entities, calls = activation_scan

    def resolve(*a, **k):
        if stop == "unreachable":
            raise tiers.ResolverUnavailable("owned unavailable resolver")
        return {"PLANE_EMIT_ENABLED": tiers.Resolution("PLANE_EMIT_ENABLED", "0", "fleet", paths.env_file)}
    monkeypatch.setattr(tiers, "resolve", resolve)
    monkeypatch.setattr(api, "emit_batch", lambda root, batch, **k: calls.append(batch) or [
        api.EmitOutcome(str(i), "committed") for i in range(len(batch))])
    contexts = [SimpleNamespace(paths=paths, fleet=fleet)]
    with pytest.raises(activation_identity.ActivationRefusal, match="registry scan"):
        activation_identity.preflight_registry_scan(contexts)
    activation_identity.preflight_registry_scan(contexts, approved=True)
    assert not calls and registry.run_generate_scan(paths, fleet, require_commit=True)["recording"] == "committed"
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "1")  # only this process can still turn it off
    with pytest.raises(activation_identity.ActivationRefusal, match="PLANE_EMIT_DISABLED=1 in this command"):
        activation_identity.preflight_registry_scan(contexts, approved=True)


def test_activation_scan_refusal_reads_the_winning_tier_through_the_shipped_resolver(tmp_path, monkeypatch):
    """#2611: the question activation asks before its record resolves the tier
    cascade the scan resolves, through the runtime's own resolver. Only the
    winning tier's exact 0 refuses, and the refusal names that file."""
    from claudlobby.plane import registry_emit as registry
    root = _fleet_root(tmp_path, armed=False)  # the root tier says 0
    fleet_dir = root / "local" / "test-fleet"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "fleet.yaml").write_text((root / "fleet.yaml").read_text())
    fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
    paths = Paths(root=root, package=source_package(), fleet_dir=fleet_dir)
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")
    monkeypatch.delenv("PLANE_EMIT_ENABLED", raising=False)
    opted_out = "PLANE_EMIT_ENABLED=0 in {} opts fleet test-fleet out of the registry scan"
    refusal = registry.activation_scan_refusal(paths, fleet)
    assert refusal.startswith(opted_out.format(root / ".env"))
    assert refusal.endswith("that a new team or bot needs before it starts;"
                            " remove that line, then run host update continue")
    # A refused addition is cleared, so there is nothing to continue.
    for adding in ("team", "bot"):
        assert registry.activation_scan_refusal(paths, fleet, adding=adding).endswith(
            f"; remove that line, then add the {adding} again")
    monkeypatch.setenv("PLANE_EMIT_ENABLED", "0")
    assert registry.activation_scan_refusal(paths, fleet).endswith(
        "; unset it, then run host update continue")
    assert registry.activation_scan_refusal(paths, fleet, adding="bot").endswith("; unset it, then add the bot again")
    monkeypatch.delenv("PLANE_EMIT_ENABLED")
    (fleet_dir / ".env").write_text("PLANE_EMIT_ENABLED=1\n")  # the fleet tier wins
    assert registry.activation_scan_refusal(paths, fleet) is None
    (root / ".env").unlink()
    (fleet_dir / ".env").write_text("PLANE_EMIT_ENABLED=0\n")
    assert registry.activation_scan_refusal(paths, fleet).startswith(opted_out.format(fleet_dir / ".env"))
    (fleet_dir / ".env").unlink()
    assert registry.activation_scan_refusal(paths, fleet) is None


def test_removing_the_line_clears_the_refusal_of_a_first_fleet_update(staging_case, monkeypatch):  # noqa: F811
    """What the tier refusal says: the .env levels are no input of the render, so the prepare stage
    reads them as they are and goes on. Once the update is approved it does not ask them again."""
    from types import SimpleNamespace
    from claudlobby import config_staging, update_operation
    from claudlobby.activation_identity import ActivationRefusal
    from claudlobby.config_plan import read_rendered
    case = staging_case
    monkeypatch.setenv("PLANE_EMIT_DISABLED", "0")
    monkeypatch.delenv("PLANE_EMIT_ENABLED", raising=False)
    env = case.root / ".env"
    env.write_text("export PLANE_EMIT_ENABLED=0\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    record = {"request_id": "rid", "target": plan.revision, "config_fingerprint": None, "finalized": False,
              "phase": "prepare", "initialization_scope": {"directory": str(case.root / "units"), "manifests": []}}
    store = SimpleNamespace(root=case.root, installation=case.package.installation,
                            _assert_locked=lambda: None, load=lambda: record)

    class PastTheScan(Exception):
        """The next thing the prepare stage does: it reads the native catalog."""

    def catalog(*_args):
        raise PastTheScan

    def prepare():  # the update's prepare stage, on the render it retained
        update_operation.prepare_operation(store, read_rendered(case.root, plan.fingerprint),
                                           SimpleNamespace(package=case.package, read=catalog), case.root / "units",
                                           Path("/python"), "rid", initialize=True)

    with pytest.raises(ActivationRefusal, match="remove that line, then run host update continue"):
        prepare()
    env.write_text("")  # the operator removes the line
    with pytest.raises(PastTheScan):
        prepare()
    env.write_text("export PLANE_EMIT_ENABLED=0\n")
    with pytest.raises(ActivationRefusal, match="remove that line"):
        prepare()
    record.update(finalized=True, config_fingerprint=plan.fingerprint)
    with pytest.raises(PastTheScan):
        prepare()


@pytest.mark.parametrize("failure", ["spooled", "staged", "exception", "short-list"])
def test_activation_scan_discloses_partial_commits_and_never_accepts_a_pending_chunk(
        activation_scan, monkeypatch, failure):
    registry, api, _, paths, fleet, entities, calls = activation_scan
    entities.extend(("library_item", f"shared/skills/item-{i}", {}) for i in range(100))
    def emit(root, batch, *, require_commit):
        assert root == paths.root and require_commit is True and len(batch) <= 50
        calls.append(batch)
        if len(calls) == 1:
            return [api.EmitOutcome(str(i), "committed") for i in range(len(batch))]
        if failure == "exception":
            raise OSError("owned interrupted store")
        if failure == "short-list":
            return []
        return [api.EmitOutcome(str(i), failure) for i in range(len(batch))]
    monkeypatch.setattr(api, "emit_batch", emit)
    with pytest.raises(registry.RegistryScanError) as caught:
        registry.run_generate_scan(paths, fleet, require_commit=True)
    summary = caught.value.summary
    assert len(calls) == summary["attempted_chunks"] == 2  # Never reaches scan_completed.
    assert summary["committed_chunks"] == 1 and summary["outcomes"]["committed"] == 50
    assert summary["recording"] != "committed" and summary["event_count"] == len(entities) + 1
    if failure == "exception":
        assert summary["recording"] == "unknown" and isinstance(caught.value.__cause__, OSError)


def test_activation_committed_scan_seeds_existing_identity_binding(
        tmp_path, monkeypatch, *, scratch_plane_env):
    """Real assembler + ingest + SQL; host probes are not identity evidence."""
    from dataclasses import replace
    from claudlobby import env_tiers
    from claudlobby.claude_version import Measurement
    from claudlobby.context import load_context
    from claudlobby.operation_context import bind_task_context
    from claudlobby.plane import registry_emit as registry
    root = _fleet_root(tmp_path)
    package = replace(source_package(), library=root / "library")
    monkeypatch.setattr(env_tiers, "resolve", lambda *a, **k: {})
    monkeypatch.setattr(registry, "measure_claude_version", lambda *a: Measurement("2.1.0", None))
    first = _scan(root, scratch_plane_env=scratch_plane_env, package=package, require_commit=True)
    assert first["complete"] and first["recording"] == "committed"
    assert first["attempted_chunks"] == first["committed_chunks"]
    assert sum(first["outcomes"].values()) == first["event_count"]
    context = load_context(Paths(root=root, package=package), bot="lead")
    frozen = bind_task_context(context, origin=context)
    assert frozen.caller == frozen.bots["lead"] and len(frozen.bots) == 2
    again = _scan(root, scratch_plane_env=scratch_plane_env, package=package, require_commit=True)
    assert again["outcomes"]["duplicate"] == again["entities"]
    assert again["outcomes"]["committed"] == 1 and again["recording"] == "committed"


def test_without_a_database_the_registry_and_doctor_point_at_the_first_setup(tmp_path):
    import subprocess
    import sys
    root = _fleet_root(tmp_path)
    base = [sys.executable, "-m", "claudlobby", "--root", str(root), "plane"]
    registry = subprocess.run(base + ["registry", "--json"], capture_output=True, text=True, timeout=120)
    assert json.loads(registry.stdout)["error"]["hint"] == (
        "The first team's setup initializes the Plane; finish it with claudlobby host update continue.")
    doctor = subprocess.run(base + ["doctor"], capture_output=True, text=True, timeout=120)
    assert "recording blocked until the first setup initializes the plane" in doctor.stdout + doctor.stderr
