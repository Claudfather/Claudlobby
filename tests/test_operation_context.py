"""Existing identities on real SQLite; no emit, lazy repair, or native runtime."""

import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby.operation_context import (
    OperationContextError, OperationContextUnavailableError,
    canonical_task_provenance_alias, resolve_task_context, resolve_task_mutation_context,
    resolve_operation_scope,
)
from claudlobby.active_config import context_from_plan
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.identity import resolve
from claudlobby.plane.ids import ensure_host_uid
from claudlobby.task_operations import TaskConflictError, _identities, admit, assign
from tests.package_fixtures import source_package
from tests.plane_setup import initialize_plane
from tests.test_task_audit import _insert


@pytest.fixture
def estate(tmp_path, monkeypatch):
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "BOT_ID", "BOT_NAME", "BOT_DIR", "FLEET_ROOT"):
        monkeypatch.delenv(key, raising=False)
    path = initialize_plane(tmp_path)
    host = ensure_host_uid(tmp_path / "state")
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    ids = {}
    def identity(kind, alias, parent=None):
        uid = resolve(conn, kind, alias, now="2026-09-28T00:00:00Z", parent_uid=parent)
        conn.execute("UPDATE identity_registry SET provisional=0 WHERE uid=?", (uid,))
        ids[kind, alias] = uid
        return uid
    def snapshot(kind, alias, uid, fleet_uid, payload):
        _insert(conn, "registry_snapshots", entity_type=kind, entity_alias=alias,
                entity_uid=uid, fleet_uid=fleet_uid, payload=json.dumps(payload),
                payload_hash="fixture-hash", cause="generate", scan_id="fixture-scan")
        conn.execute("UPDATE registry_snapshots SET host_uid=?", (host,))
    for name in ("origin", "target"):
        directory = tmp_path / "local" / name
        directory.mkdir(parents=True)
        (directory / "fleet.yaml").write_text(json.dumps({"fleet": {
            "name": name, "service_prefix": name, "manager": "manager", "system_defaults": False,
            "bots": {bot: {"expertise": ["software-engineering"], "channels": []}
                     for bot in ("manager", "worker")}}}))
        fleet_uid = identity("fleet", name)
        snapshot("fleet", name, fleet_uid, fleet_uid, {
            "alias": name, "service_prefix": name, "manager": "manager", "roster": ["manager", "worker"],
            "defaults_summary": {"model": "", "account": "default", "list_tier_hashes": {}},
            "vault_binding": {}, "declared_hash": "fixture", "schema_version": "1"})
        for bot in ("manager", "worker"):
            alias = f"bot:{name}/{bot}"
            # Ingest normally leaves these null; retain a real origin parent
            # on the caller to catch destination-scoped authority substitution.
            identity("actor", alias, fleet_uid if name == "origin" else None)
            instance = identity("bot_instance", alias)
            snapshot("bot", alias, instance, fleet_uid, {
                "alias": alias, "account": "default", "service": name + "." + bot, "model": "opus",
                "posture": {"permissions_mode": "plan"}, "composed_hashes": {},
                "declared_hash": "fixture", "schema_version": "1"})
    identity("actor", "human:operator", ids["fleet", "origin"])
    conn.execute("UPDATE identity_registry SET provisional=1 WHERE alias='human:operator'")
    builder = ConfigPlanBuilder(tmp_path, ("origin", "target"), effects={"fleet_manifests": {}, "fleet_sources": {}})
    for name in ("origin", "target"):
        directory = tmp_path / "local" / name
        manifest, projects = directory / "fleet.yaml", directory / "projects.yaml"
        builder.effects["fleet_manifests"][name] = str(manifest)
        builder.effects["fleet_sources"][name] = {
            "fleet": {"path": str(manifest), "sha256": builder.input_content(manifest)},
            "projects": {"path": str(projects), "sha256": builder.input_content(projects)},
        }
    plan = builder.freeze("a" * 40)
    # Selection/admission has separate real-journal coverage. Keep the actual
    # frozen parser and registry here, with an explicit recorded-plan boundary.
    def active_context(*, root=None, fleet=None, bot=None, package=None):
        assert root is None or root == tmp_path
        return context_from_plan(plan, fleet, bot=bot, package=package)
    monkeypatch.setattr("claudlobby.operation_context.resolve_active_context", active_context)
    yield tmp_path, conn, ids
    conn.close()


def _generated(monkeypatch, root):
    for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_NAME": "origin", "BOT_ID": "manager",
                       "BOT_NAME": "Manager Display Name", "FLEET_ROOT": str(root / "local/origin"),
                       "BOT_DIR": str(root / "local/origin/runtime/bots/manager")}.items():
        monkeypatch.setenv(key, value)


def _tree(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mode)
            for p in root.rglob("*") if p.is_file()}


def test_generated_fleet_timer_binds_scope_without_inventing_bot_origin(estate, monkeypatch):
    root, _, _ = estate
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(root))
    monkeypatch.setenv("CLAUDLOBBY_FLEET", "origin")
    monkeypatch.setenv("FLEET_ROOT", str(root / "local/origin"))
    selected, origin = resolve_operation_scope(root=root, fleet="origin", package=source_package())
    assert selected.fleet.name == "origin" and origin is None
    for bad in ("", str(root / "local/target")):
        monkeypatch.setenv("FLEET_ROOT", bad)
        with pytest.raises(OperationContextError, match="FLEET_ROOT"):
            resolve_operation_scope(root=root, fleet="origin", package=source_package())
    monkeypatch.setenv("FLEET_ROOT", str(root / "local/origin"))
    with pytest.raises(OperationContextError, match="carrier conflicts"):
        resolve_operation_scope(root=root, fleet="target", package=source_package())
    monkeypatch.setenv("BOT_DIR", str(root / "local/origin/runtime/bots/worker"))
    with pytest.raises(OperationContextError, match="generated bot paths"):
        resolve_operation_scope(root=root, fleet="origin", package=source_package())


def test_cross_fleet_destination_preserves_frozen_origin_without_writes(estate, monkeypatch):
    root, conn, ids = estate
    _generated(monkeypatch, root)
    before = _tree(root)
    ctx = resolve_task_context(fleet="target", package=source_package())
    assert ctx.context.fleet.name == "target" and ctx.fleet_uid == ids["fleet", "target"]
    assert ctx.caller.alias == "bot:origin/manager" and ctx.caller.uid == ids["actor", ctx.caller.alias]
    assert ctx.caller_fleet_uid == ids["fleet", "origin"]
    assert canonical_task_provenance_alias(ctx, ctx.caller.alias) == ctx.caller.alias
    assert ctx.bots["worker"].uid == ids["actor", "bot:target/worker"]
    _identities(ctx, conn, (ctx.caller, ctx.bots["worker"]))  # Same write-boundary identity check.
    with pytest.raises(TaskConflictError, match="only within its origin fleet"):
        assign(ctx, str(uuid4()), "wi_" + "a" * 32, bot_id="worker")
    assert not (root / "state/requests").exists()
    assert conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 0
    with pytest.raises(TypeError):
        ctx.bots["worker"] = ctx.caller
    local = resolve_task_context(package=source_package())
    assert local.fleet_uid == local.caller_fleet_uid == ids["fleet", "origin"]
    with pytest.raises(OperationContextError, match="origin conflicts"):
        resolve_task_context(fleet="target", operator_alias="human:operator", package=source_package())
    assert _tree(root) == before


def test_explicit_human_remains_portable_and_missing_host_is_never_minted(estate, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", str(uuid4()))
    root, conn, ids = estate
    before = _tree(root)
    ctx = resolve_task_context(root=root, fleet="target", operator_alias="human:operator", package=source_package())
    assert ctx.caller.uid == ids["actor", "human:operator"] and ctx.caller_fleet_uid is None
    assert ctx.session_uid is None
    _identities(ctx, conn, (ctx.caller, ctx.bots["worker"]))
    with pytest.raises(OperationContextError, match="identify an existing human"):
        resolve_task_context(root=root, fleet="target", package=source_package())
    with pytest.raises(OperationContextError, match="identity is missing"):
        resolve_task_context(root=root, fleet="target", operator_alias="human:unknown", package=source_package())
    assert _tree(root) == before
    (root / "state/host-uid").unlink()
    missing = _tree(root)
    with pytest.raises(OperationContextError, match="host identity"):
        resolve_task_context(root=root, fleet="target", operator_alias="human:operator", package=source_package())
    assert _tree(root) == missing


def test_cold_local_operator_is_committed_once_before_mutation_and_read_stays_pure(estate, monkeypatch):
    root, conn, _ = estate
    monkeypatch.setattr("claudlobby.operation_context.pwd.getpwuid",
                        lambda uid: SimpleNamespace(pw_name="123.user"))
    before = _tree(root)
    with pytest.raises(OperationContextError, match="identify an existing human"):
        resolve_task_context(root=root, fleet="target", package=source_package())
    with pytest.raises(OperationContextError, match="identity is missing"):
        resolve_task_context(root=root, fleet="target", operator_alias="human:123.user",
                             package=source_package())
    assert _tree(root) == before

    first = resolve_task_mutation_context(root=root, fleet="target", package=source_package())
    created = admit(first, str(uuid4()), title="First local task")
    assert created.task.created_by_uid == first.caller.uid
    second = resolve_task_mutation_context(root=root, fleet="origin", package=source_package())
    assert first.caller == second.caller
    assert first.caller.alias == "human:123.user" and first.caller_fleet_uid is None
    assert tuple(conn.execute("SELECT uid, provisional, parent_uid FROM identity_registry "
                              "WHERE kind='actor' AND alias=?", (first.caller.alias,)).fetchone()) == (
                            first.caller.uid, 1, None)
    rows = conn.execute("SELECT subject_uid FROM events WHERE kind='system' "
                        "AND event='operator_first_seen' AND subject_alias=?",
                        (first.caller.alias,)).fetchall()
    assert len(rows) == 1 and rows[0][0] == first.caller.uid
    read = resolve_task_context(root=root, fleet="target", operator_alias="human:123.user",
                                package=source_package())
    assert read.caller == first.caller


def test_one_persons_first_commands_for_two_teams_at_one_moment_are_both_recorded(estate, monkeypatch):
    """Each of the two finds no record of the person yet, and each tells of its own team."""
    root, conn, _ = estate
    monkeypatch.setattr("claudlobby.operation_context.pwd.getpwuid",
                        lambda uid: SimpleNamespace(pw_name="123.user"))
    beside = []

    def record(root_arg, batch, *, require_commit):
        if not beside:
            beside.append(None)
            beside[0] = resolve_task_mutation_context(root=root, fleet="target", package=source_package())
        return emit_batch(root_arg, batch, require_commit=require_commit)

    monkeypatch.setattr("claudlobby.plane.emit_api.emit_batch", record)
    here = resolve_task_mutation_context(root=root, fleet="origin", package=source_package())
    assert here.caller == beside[0].caller and here.caller.alias == "human:123.user"
    rows = conn.execute("SELECT subject_uid, fleet_uid FROM events WHERE event = 'operator_first_seen'").fetchall()
    assert {row[0] for row in rows} == {here.caller.uid} and len({row[1] for row in rows}) == len(rows) == 2


def test_cold_operator_refuses_uncommitted_recording_and_generated_bypass(estate, monkeypatch):
    root, conn, _ = estate
    monkeypatch.setattr("claudlobby.operation_context.pwd.getpwuid",
                        lambda uid: SimpleNamespace(pw_name="colduser"))
    calls = []
    def unavailable(root_arg, batch, *, require_commit):
        calls.append((root_arg, batch, require_commit))
        raise sqlite3.OperationalError("recording unavailable")
    monkeypatch.setattr("claudlobby.plane.emit_api.emit_batch", unavailable)
    with pytest.raises(OperationContextUnavailableError, match="could not be recorded") as failed:
        resolve_task_mutation_context(root=root, fleet="target", package=source_package())
    assert failed.value.code == "unavailable"
    assert len(calls) == 1 and calls[0][0] == root and calls[0][2] is True
    assert calls[0][1][0]["payload"]["subject"] == "human:colduser"
    assert conn.execute("SELECT COUNT(*) FROM identity_registry WHERE alias='human:colduser'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 0
    assert not (root / "state/requests").exists()

    _generated(monkeypatch, root)
    bot = resolve_task_mutation_context(fleet="origin", package=source_package())
    assert bot.caller.alias == "bot:origin/manager"
    with pytest.raises(OperationContextError, match="origin conflicts") as conflict:
        resolve_task_mutation_context(fleet="target", operator_alias="human:colduser",
                                      package=source_package())
    assert conflict.value.code == "conflict"
    monkeypatch.setenv("BOT_ID", "")
    with pytest.raises(ValueError, match="invalid generated selector"):
        resolve_task_mutation_context(root=root, fleet="target", package=source_package())
    monkeypatch.delenv("BOT_ID")
    monkeypatch.delenv("BOT_NAME")
    with pytest.raises(OperationContextError, match="generated bot paths"):
        resolve_task_mutation_context(root=root, fleet="target", package=source_package())
    assert len(calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM identity_registry WHERE alias='human:colduser'").fetchone()[0] == 0


def test_unreadable_existing_registry_is_unavailable(estate, monkeypatch):
    root, _, _ = estate
    def unavailable(_path):
        raise sqlite3.OperationalError("cannot open registry")
    monkeypatch.setattr("claudlobby.operation_context.connect_ro", unavailable)
    with pytest.raises(OperationContextUnavailableError) as failed:
        resolve_task_context(root=root, fleet="target", operator_alias="human:operator",
                             package=source_package())
    assert failed.value.code == "unavailable"


@pytest.mark.parametrize(("key", "value"), [
    ("BOT_ID", ""), ("CLAUDLOBBY_FLEET", "target"), ("BOT_DIR", "/nonexistent/wrong-bot"),
    ("CLAUDLOBBY_ROOT", ""),
])
def test_explicit_destination_does_not_bypass_malformed_origin(estate, monkeypatch, key, value):
    root, _, _ = estate
    _generated(monkeypatch, root)
    monkeypatch.setenv(key, value)
    before = _tree(root)
    with pytest.raises(ValueError):
        resolve_task_context(root=root, fleet="target", package=source_package())
    assert _tree(root) == before


@pytest.mark.parametrize("damage", ["missing", "provisional", "foreign-parent", "foreign-host", "ambiguous"])
def test_registry_uncertainty_refuses_instead_of_minting_or_selecting_latest(estate, monkeypatch, damage):
    root, conn, ids = estate
    _generated(monkeypatch, root)
    alias = "bot:target/worker"
    if damage == "missing":
        conn.execute("DELETE FROM identity_registry WHERE kind='actor' AND alias=?", (alias,))
    elif damage == "provisional":
        conn.execute("UPDATE identity_registry SET provisional=1 WHERE kind='actor' AND alias=?", (alias,))
    elif damage == "foreign-parent":
        conn.execute("UPDATE identity_registry SET parent_uid=? WHERE kind='actor' AND alias=?",
                     (ids["fleet", "origin"], alias))
    elif damage == "foreign-host":
        conn.execute("UPDATE registry_snapshots SET host_uid=? WHERE entity_alias=?", ("host_" + "f" * 32, alias))
    else:
        row = dict(conn.execute("SELECT * FROM registry_snapshots WHERE entity_alias=?", (alias,)).fetchone())
        for key in ("ingest_seq", "event_id", "schema_version", "occurred_at", "ingested_at", "host_uid", "origin", "emitter"):
            row.pop(key)
        _insert(conn, "registry_snapshots", **row)
    before = _tree(root)
    with pytest.raises(OperationContextError):
        resolve_task_context(fleet="target", package=source_package())
    assert _tree(root) == before


def test_caller_session_uid_reads_only_the_measured_agent_cli_env():
    from claudlobby.operation_context import caller_session_uid
    from claudlobby.plane.ids import derive_session_uid
    # C11 (2026-10-05, including tmux): every child has the marker, main too.
    session = str(uuid4())
    env = {"CLAUDE_CODE_SESSION_ID": session}
    assert caller_session_uid(env) == derive_session_uid(session)
    assert caller_session_uid({**env, "CLAUDLOBBY_AGENT_CLI": "claude"}) == caller_session_uid(env)
    assert caller_session_uid({**env, "CLAUDE_CODE_CHILD_SESSION": "1"}) == caller_session_uid(env)
    for cli in ("", "codex", "gemini"):
        assert caller_session_uid({**env, "CLAUDLOBBY_AGENT_CLI": cli}) is None
    assert caller_session_uid({**env, "CLAUDLOBBY_AGENT_CLI": "codex",
                               "CODEX_SESSION_ID": "one", "CODEX_THREAD_ID": "other"}) is None
    for raw in (None, "", "  ", "caller-session", session + "\n", session.replace("-", ""), "{" + session + "}"):
        assert caller_session_uid({} if raw is None else {"CLAUDE_CODE_SESSION_ID": raw}) is None


def test_registry_manager_binding_ignores_the_ambient_session(estate, monkeypatch):
    from dataclasses import replace
    from claudlobby.operation_context import bind_task_context

    root, _, _ = estate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", str(uuid4()))
    selected, origin = resolve_operation_scope(root=root, fleet="origin", package=source_package())
    assert origin is None
    manager = replace(selected, bot_id=selected.fleet.manager)
    assert bind_task_context(selected, origin=manager).session_uid is None


def test_generated_origin_binds_the_callers_session_uid(estate, monkeypatch):
    from claudlobby.plane.ids import derive_session_uid
    root, _, _ = estate
    _generated(monkeypatch, root)
    session = str(uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert resolve_task_mutation_context(fleet="origin", package=source_package()).session_uid == derive_session_uid(session)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert resolve_task_mutation_context(fleet="origin", package=source_package()).session_uid is None


def test_codex_session_uses_its_primary_id_and_requires_matching_alias():
    from claudlobby.operation_context import caller_session_uid
    from claudlobby.plane.ids import derive_session_uid

    native = str(uuid4())
    env = {"CLAUDLOBBY_AGENT_CLI": "codex", "CLAUDE_CODE_SESSION_ID": str(uuid4())}
    primary = dict(env, CODEX_SESSION_ID=native)
    expected = derive_session_uid(native, "codex")
    assert caller_session_uid(primary) == expected != derive_session_uid(native)
    assert caller_session_uid(dict(primary, CODEX_THREAD_ID=native)) == expected
    assert caller_session_uid(dict(env, CODEX_THREAD_ID=native)) is None
    assert caller_session_uid(dict(primary, CODEX_THREAD_ID=str(uuid4()))) is None
    for bad in ("", " ", "not-a-session", native + "\n", native.replace("-", ""), "{" + native + "}"):
        assert caller_session_uid(dict(primary, CODEX_THREAD_ID=bad)) is None
        assert caller_session_uid(dict(env, CODEX_SESSION_ID=bad, CODEX_THREAD_ID=bad)) is None


def test_generated_session_matches_the_declared_origin(estate, monkeypatch):
    from claudlobby.operation_context import caller_session_uid
    from claudlobby.plane.ids import derive_session_uid

    root, _, _ = estate
    _generated(monkeypatch, root)
    _, origin = resolve_operation_scope(root=root, fleet="target", package=source_package())
    native = str(uuid4())
    env = {"CLAUDLOBBY_AGENT_CLI": "codex", "CODEX_SESSION_ID": native}
    assert caller_session_uid(env, origin=origin) is None
    origin.fleet.bots[origin.bot_id].agent_cli = "codex"
    assert caller_session_uid(env, origin=origin) == derive_session_uid(native, "codex")
    assert caller_session_uid({"CLAUDE_CODE_SESSION_ID": native}, origin=origin) is None
