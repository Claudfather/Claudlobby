"""Pending authoring edits cannot change active routing or project closeability."""

from dataclasses import replace
from copy import deepcopy
import json
import stat
from types import SimpleNamespace

import pytest

from claudlobby import active_config, activation_identity, activation_state, operation_context
from claudlobby import config, config_evidence as evidence
from claudlobby.config import load_fleet
from claudlobby.config_plan import ConfigPlanBuilder, PlanError, RenderedConfiguration, read_rendered
from claudlobby.installation import Installation
from tests.package_fixtures import source_package


@pytest.fixture
def frozen(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    installation = Installation(tmp_path / "installation", root)
    package = replace(source_package(), installation=installation, source_revision="a"*40, artifact_id="")
    manifest = root / "fleet.yaml"
    manifest.write_text(json.dumps({"fleet": {
        "name": "example", "manager": "manager", "service_prefix": "com.example",
        "system_defaults": False, "bots": {
            "manager": {"expertise": ["orchestration"]},
            "worker": {"expertise": ["engineering"], "scope": {"repos": ["owner/repo"]}},
        },
    }}))
    projects = root / "projects.yaml"
    return root, manifest, projects, _fleet_builder(root, manifest, projects), package


def _fleet_builder(root, manifest, projects):
    builder = ConfigPlanBuilder(root, fleets=("example",),
                               effects={"fleet_manifests": {"example": str(manifest)}})
    builder.effects["fleet_sources"] = {"example": {
        "fleet": {"path": str(manifest), "sha256": builder.input_content(manifest)},
        "projects": {"path": str(projects), "sha256": builder.input_content(projects)},
    }}
    return builder


def _commit(plan, package):
    snapshot = active_config.snapshot_from_plan(plan,package.installation,package.source_revision)
    active_config.publish_current_config(snapshot,installation=package.installation,expected_previous=None)


def test_active_configuration_ignores_unactivated_edits_and_removed_sources(frozen):
    root, manifest, projects, builder, package = frozen
    expected = load_fleet(manifest)
    plan = builder.freeze(package.source_revision)
    _commit(plan, package)  # Real durable records only; no native lifecycle is asserted.
    document = json.loads(manifest.read_text())
    document["fleet"]["manager"] = "worker"
    manifest.write_text(json.dumps(document))
    projects.write_text("projects: {other: {repos: [owner/other], validation: {tier: operator}}}\n")
    with pytest.raises(PlanError, match="input changed"):
        plan.check_fresh()
    manifest.unlink()
    projects.unlink()
    context = active_config.resolve_active_context(root=root, bot="worker", package=package)
    assert (context.fleet, context.merged_defaults) == expected
    assert context.fleet.manager == "manager" and context.fleet.projects_derived
    assert context.paths.fleet_yaml == manifest and context.bot_id == "worker"
    with pytest.raises(PlanError, match="no selected frozen fleet"):
        active_config.resolve_active_context(root=root, fleet="not-active", package=package)
    with pytest.raises(PlanError, match="managed Git installation"):
        active_config.resolve_active_context(root=root, package=source_package())


def test_declared_project_source_and_link_target_are_frozen_by_the_shared_parser(frozen):
    root, manifest, projects, builder, package = frozen
    target = root / "project-source.yaml"
    target.write_text("projects: {declared: {repos: [owner/repo], validation: {tier: review}}}\n")
    projects.symlink_to(target)
    # A new proposal is required when an absent source becomes present.
    with pytest.raises(PlanError, match="input changed"):
        builder.input_content(projects)
    builder = _fleet_builder(root, manifest, projects)
    expected = load_fleet(manifest)
    plan = builder.freeze(package.source_revision)
    _commit(plan, package)
    document = json.loads(manifest.read_text())
    document["fleet"]["manager"] = "worker"
    manifest.write_text(json.dumps(document))
    target.write_text("projects: {declared: {repos: [owner/other], validation: {tier: human}}}\n")
    context = active_config.resolve_active_context(root=root, package=package)
    assert (context.fleet, context.merged_defaults) == expected
    assert context.fleet.manager == "manager"
    assert not context.fleet.projects_derived and set(context.fleet.projects) == {"declared"}
    assert context.fleet.projects["declared"].repos == ["owner/repo"]
    assert context.fleet.projects["declared"].validation.tier == "review"
    with pytest.raises(PlanError, match="input changed"):
        plan.check_fresh()
    manifest.unlink()
    projects.unlink()
    target.unlink()
    context = active_config.resolve_active_context(root=root, package=package)
    assert (context.fleet, context.merged_defaults) == expected
    assert context.fleet.manager == "manager"
    assert context.fleet.projects["declared"].validation.tier == "review"


def test_committed_snapshot_does_not_reread_pending_render_or_authored_fallback(frozen):
    root, manifest, projects, builder, package = frozen
    plan = builder.freeze(package.source_revision)
    _commit(plan, package)
    digest = plan.effects["fleet_sources"]["example"]["fleet"]["sha256"]
    blob = plan.directory / "files" / digest
    blob.write_text("changed pending render bytes")
    with pytest.raises(PlanError, match="changed staged content"):
        read_rendered(root, plan.fingerprint)
    assert active_config.resolve_active_context(root=root, package=package).fleet.manager == "manager"
    blob.unlink()
    manifest.unlink()
    assert active_config.resolve_active_context(root=root, package=package).fleet.manager == "manager"


def test_selected_active_fleet_refuses_redirected_directory(frozen):
    root, original_manifest, _, builder, package = frozen
    fleet_dir = root / "local" / "example"
    fleet_dir.mkdir(parents=True)
    manifest = fleet_dir / "fleet.yaml"
    manifest.write_bytes(original_manifest.read_bytes())
    projects = fleet_dir / "projects.yaml"
    builder = _fleet_builder(root, manifest, projects)
    plan = builder.freeze(package.source_revision)
    _commit(plan, package)
    assert active_config.resolve_active_context(root=root, package=package).paths.fleet_dir == fleet_dir

    other = root / "local" / "other"
    other.mkdir()
    (other / "fleet.yaml").write_text("fleet: {name: other}\n")
    fleet_dir.rename(root / "local" / "parked")
    fleet_dir.symlink_to(other, target_is_directory=True)
    with pytest.raises(PlanError, match="active fleet directory is redirected"):
        active_config.resolve_active_context(root=root, package=package)


@pytest.fixture
def git_snapshot(frozen):
    root, manifest, projects, builder, _ = frozen
    installation = Installation(root.parent / "installation", root)
    revision = "a" * 40
    package = replace(source_package(), installation=installation, source_revision=revision,
                      artifact_id="", content_sha256="")
    builder.file(root / "runtime/bots/worker/bot.conf", b"frozen generated bytes\n", mode=0o600)
    builder.tree(root / "runtime/bots/worker/.claude/skills", {"example/SKILL.md": (b"skill", 0o644)})
    plan = builder.freeze(package.source_revision)
    return root, manifest, projects, plan, installation, package


@pytest.fixture
def git_registry(git_snapshot):
    root = git_snapshot[0]
    host = "host_" + "1" * 32
    path = root / "state/host-uid"
    path.write_text(host + "\n")
    path.chmod(0o600)
    return [{"fleet": "example", "bindings": {
        "host_uid": host, "fleet_uid": "fleet_" + "2" * 32,
        "manager_uid": "actor_" + "3" * 32,
        "bots": {"manager": "actor_" + "3" * 32, "worker": "actor_" + "4" * 32}}}]


def test_git_uninitialized_identity_keeps_context_readable_but_refuses_actions(git_snapshot, monkeypatch):
    root, _, _, plan, installation, package = git_snapshot
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    assert snapshot["identities"] is None
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    monkeypatch.setattr(activation_state, "read_selection", lambda *_: pytest.fail("sealed fallback"))
    assert active_config.resolve_active_context(root=root, package=package).fleet.manager == "manager"
    with pytest.raises(activation_state.ActivationError, match="not initialized"):
        activation_identity.read_current_identity_bindings(root, "example", package=package)


def test_native_placement_is_part_of_the_committed_configuration(git_snapshot):
    root, _, _, plan, installation, package = git_snapshot
    placement = {"manager": "Linux", "domain": "", "directory": str(root.parent / "native-units")}
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision,
                                                supervision=placement)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    saved = active_config.read_current_config(root, installation=installation)
    assert saved["supervision"] == placement
    saved["supervision"]["directory"] = str(root.parent / "other-units")
    with pytest.raises(PlanError, match="fingerprint"):
        active_config._validate_snapshot(saved, installation)
    with pytest.raises(PlanError, match="placement"):
        active_config.snapshot_from_plan(plan, installation, package.source_revision,
                                         supervision={"manager": "Linux", "domain": "", "directory": str(root / "runtime")})


def test_git_identity_is_committed_with_frozen_roster_and_current_host(git_snapshot, git_registry, monkeypatch):
    root, manifest, _, plan, installation, package = git_snapshot
    identities = activation_identity.identity_bindings_from_registry(plan, git_registry, package=package)
    assert set(identities) == {"schema", "host_uid", "fleets"}
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision, identities=identities)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    monkeypatch.setattr(activation_state, "read_selection", lambda *_: pytest.fail("sealed fallback"))
    manifest.unlink()  # Existing committed identities do not rediscover authoring or Plane.
    selected = activation_identity.read_current_identity_bindings(root, "example", package=package)
    assert selected == {**git_registry[0]["bindings"], "manager": "manager"}
    identities["fleets"]["example"]["bots"]["worker"] = "actor_" + "5" * 32
    assert activation_identity.read_current_identity_bindings(root, "example", package=package) == selected
    (root / "state/host-uid").write_text("host_" + "6" * 32 + "\n")
    with pytest.raises(PlanError, match="identity"):
        activation_identity.read_current_identity_bindings(root, "example", package=package)


@pytest.mark.parametrize("drift", ["host", "fleet", "manager", "bot", "ambiguous"])
def test_git_identity_commit_refuses_foreign_or_torn_bindings(git_snapshot, git_registry, drift):
    _, _, _, plan, installation, package = git_snapshot
    identities = activation_identity.identity_bindings_from_registry(plan, git_registry, package=package)
    item = identities["fleets"]["example"]
    if drift == "host":
        identities["host_uid"] = "host_" + "0" * 32
    elif drift == "fleet":
        identities["fleets"]["other"] = identities["fleets"].pop("example")
    elif drift == "manager":
        item["manager"] = "worker"
    elif drift == "bot":
        item["bots"].pop("worker")
    else:
        item["bots"]["worker"] = item["manager_uid"]
    with pytest.raises(PlanError, match="identity"):
        active_config.snapshot_from_plan(plan, installation, package.source_revision, identities=identities)


def test_git_registry_binding_uses_existing_read_owner_without_registration(
        git_snapshot, git_registry, monkeypatch):
    root, manifest, _, plan, _, package = git_snapshot
    original = deepcopy(git_registry[0]["bindings"])
    observed = []

    def bind(context, *, origin):
        observed.append((context.fleet.manager, origin.bot_id, set(context.fleet.bots)))
        return SimpleNamespace(host_uid=original["host_uid"], fleet_uid=original["fleet_uid"],
                               caller=SimpleNamespace(uid=original["manager_uid"]),
                               bots={name: SimpleNamespace(uid=uid) for name, uid in original["bots"].items()})

    monkeypatch.setattr(operation_context, "bind_task_context", bind)
    manifest.unlink()
    payload = activation_identity.read_registry_identity_bindings(plan, package=package)
    assert observed == [("manager", "manager", {"manager", "worker"})]
    assert payload["fleets"]["example"]["bots"] == original["bots"]
    def unavailable(*_args, **_kwargs):
        raise operation_context.OperationContextUnavailableError("registry unavailable")
    monkeypatch.setattr(operation_context, "bind_task_context", unavailable)
    with pytest.raises(activation_state.ActivationError, match="registry identity bindings are unavailable"):
        activation_identity.read_registry_identity_bindings(plan, package=package)
    assert not (root / "state/plane/plane.db").exists()


@pytest.fixture
def registry_render(git_snapshot):
    root, _, _, plan, _, package = git_snapshot
    render = RenderedConfiguration(plan.directory, root, package.source_revision, plan.fleets,
                                   plan.inputs, plan.changes, plan.effects)
    return render, package


def test_git_registry_scan_commits_frozen_roster_then_binds_existing_ids(
        registry_render, git_registry, monkeypatch):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    original = git_registry[0]["bindings"]
    observed = []

    def preflight(paths, fleet):
        observed.append(("preflight", fleet.name))
        assert paths.package == package

    def scan(paths, fleet, *, require_commit):
        observed.append(("scan", fleet.name))
        assert paths.root == render.data_root and require_commit is True
        assert fleet.manager == "manager" and set(fleet.bots) == {"manager", "worker"}
        return {"complete": True, "recording": "committed", "scan_id": "existing-scan"}

    def bind(context, *, origin):
        observed.append(("bind", context.fleet.name))
        assert origin.bot_id == context.fleet.manager
        return SimpleNamespace(host_uid=original["host_uid"], fleet_uid=original["fleet_uid"],
                               caller=SimpleNamespace(uid=original["manager_uid"]),
                               bots={name: SimpleNamespace(uid=uid) for name, uid in original["bots"].items()})

    monkeypatch.setattr(registry_emit, "activation_scan_refusal", preflight)
    monkeypatch.setattr(registry_emit, "run_generate_scan", scan)
    monkeypatch.setattr(operation_context, "bind_task_context", bind)
    (render.data_root / "fleet.yaml").unlink()
    contexts = [active_config.context_from_plan(render, "example", package=package)]
    rows = activation_identity.scan_registry(render, package=package, contexts=contexts)
    assert observed == [("preflight", "example"), ("scan", "example"), ("bind", "example")]
    assert rows == [{**git_registry[0], "scan": {
        "complete": True, "recording": "committed", "scan_id": "existing-scan"}}]
    identities = activation_identity.identity_bindings_from_registry(render, rows, package=package)
    assert identities["fleets"]["example"]["bots"] == original["bots"]
    assert not (render.data_root / "state/config.json").exists()
    assert not (render.data_root / "state/plane/plane.db").exists()


def test_registry_scan_preflights_all_fleets_before_first_emission(monkeypatch):
    from claudlobby.plane import registry_emit
    observed = []
    reasons = {"alpha": "unavailable", "beta": "opted out", "gamma": "unavailable"}

    def refusal(_paths, fleet):
        observed.append(fleet.name)
        return reasons[fleet.name]

    monkeypatch.setattr(registry_emit, "activation_scan_refusal", refusal)
    contexts = [SimpleNamespace(paths=None, fleet=SimpleNamespace(name=name)) for name in reasons]
    with pytest.raises(activation_state.ActivationRefusal, match="^unavailable; opted out$"):
        activation_identity.preflight_registry_scan(contexts)
    assert observed == list(reasons)


@pytest.mark.parametrize("refusal", ["opted out", "tier resolution unavailable"])
def test_git_registry_scan_refusal_has_no_scan_or_binding_effect(registry_render, monkeypatch, refusal):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    monkeypatch.setattr(registry_emit, "activation_scan_refusal", lambda *_: refusal)
    monkeypatch.setattr(registry_emit, "run_generate_scan", lambda *_args, **_kwargs: pytest.fail("scan"))
    monkeypatch.setattr(operation_context, "bind_task_context", lambda *_args, **_kwargs: pytest.fail("bind"))
    with pytest.raises(activation_state.ActivationRefusal, match=refusal):
        activation_identity.scan_registry(render, package=package)


@pytest.mark.parametrize("result", [None, {"complete": False, "recording": "committed"},
                                     {"complete": True, "recording": "uncommitted"}])
def test_git_registry_scan_requires_complete_committed_result_before_binding(
        registry_render, monkeypatch, result):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    monkeypatch.setattr(registry_emit, "activation_scan_refusal", lambda *_: None)
    monkeypatch.setattr(registry_emit, "run_generate_scan", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(operation_context, "bind_task_context", lambda *_args, **_kwargs: pytest.fail("bind"))
    with pytest.raises(activation_state.ActivationError, match="disabled, incomplete or uncommitted"):
        activation_identity.scan_registry(render, package=package)


def test_git_registry_scan_preserves_original_unknown_scan_exception(registry_render, monkeypatch):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    failure = registry_emit.RegistryScanError("recording unknown", {"recording": "unknown", "scan_id": "same-scan"})
    calls = []

    def scan(*_args, **_kwargs):
        calls.append("scan")
        raise failure

    monkeypatch.setattr(registry_emit, "activation_scan_refusal", lambda *_: None)
    monkeypatch.setattr(registry_emit, "run_generate_scan", scan)
    monkeypatch.setattr(operation_context, "bind_task_context", lambda *_args, **_kwargs: pytest.fail("bind"))
    with pytest.raises(registry_emit.RegistryScanError) as raised:
        activation_identity.scan_registry(render, package=package)
    assert raised.value is failure and calls == ["scan"]
    assert raised.value.summary == {"recording": "unknown", "scan_id": "same-scan"}


def test_git_registry_scan_rejects_foreign_frozen_context_before_preflight(registry_render, monkeypatch):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    context = active_config.context_from_plan(render, "example", package=package)
    monkeypatch.setattr(registry_emit, "activation_scan_refusal", lambda *_: pytest.fail("preflight"))
    with pytest.raises(activation_state.ActivationError, match="contexts differ"):
        activation_identity.scan_registry(render, package=package, contexts=[replace(context, bot_id="worker")])


def test_git_registry_scan_refuses_unavailable_binding_after_committed_scan(registry_render, monkeypatch):
    from claudlobby.plane import registry_emit
    render, package = registry_render
    observed = []

    def scan(*_args, **_kwargs):
        observed.append("committed")
        return {"complete": True, "recording": "committed"}

    def bind(*_args, **_kwargs):
        raise operation_context.OperationContextUnavailableError("existing registry unavailable")

    monkeypatch.setattr(registry_emit, "activation_scan_refusal", lambda *_: None)
    monkeypatch.setattr(registry_emit, "run_generate_scan", scan)
    monkeypatch.setattr(operation_context, "bind_task_context", bind)
    with pytest.raises(activation_state.ActivationError, match="registry identity binding failed") as raised:
        activation_identity.scan_registry(render, package=package)
    assert isinstance(raised.value.__cause__, operation_context.OperationContextUnavailableError)
    assert observed == ["committed"]


def test_git_snapshot_commit_precedes_consumers_and_survives_startup_failure(git_snapshot):
    root, manifest, projects, plan, installation, package = git_snapshot
    expected = load_fleet(manifest)
    with pytest.raises(PlanError, match="missing or invalid"):
        active_config.load_active_context(root, None, package=package)
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    assert snapshot["fleets"]["example"]["fleet"].encode() == manifest.read_bytes()
    assert snapshot["fleets"]["example"]["projects"] is None
    assert snapshot["owned_outputs"][0]["target"] == plan.changes[0].target
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    path = root / "state/config.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    inode = path.stat().st_ino
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    assert path.stat().st_ino == inode  # Recovery observes the existing commit.
    (root / "state/update.json").write_text(json.dumps({
        "schema": 1, "phase": "starting", "consumers": {"worker": {"error": "failed readiness"}}}))
    manifest.unlink()
    projects.write_text("projects: {pending: {repos: [owner/other]}}\n")
    context = active_config.load_active_context(root, None, bot="worker", package=package)
    assert (context.fleet, context.merged_defaults) == expected
    assert context.bot_id == "worker"
    # The effective record needs neither staged blobs nor any activation journal.
    import shutil
    shutil.rmtree(plan.directory)
    assert active_config.load_active_context(root, "example", package=package).fleet.manager == "manager"


def test_git_snapshot_does_not_fall_back_to_legacy_or_pending_sources(git_snapshot):
    root, manifest, _, plan, installation, package = git_snapshot
    (root / "state/selected-release.json").write_text("historical evidence never supplies current config")
    with pytest.raises(PlanError, match="missing or invalid"):
        active_config.load_active_context(root, None, package=package)
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    path = root / "state/config.json"
    path.write_text("broken snapshot")
    assert manifest.is_file()
    with pytest.raises(PlanError, match="missing or invalid"):
        active_config.load_active_context(root, None, package=package)


def test_git_snapshot_refuses_provenance_drift_and_redirects(git_snapshot, tmp_path):
    root, _, _, plan, installation, package = git_snapshot
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    with pytest.raises(PlanError, match="provenance"):
        active_config.load_active_context(root, None, package=replace(package, source_revision="b" * 40))
    other = Installation(tmp_path / "other-installation", root)
    with pytest.raises(PlanError, match="provenance"):
        active_config.read_current_config(root, installation=other)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(PlanError, match="another data root"):
        active_config.read_current_config(alias, installation=installation)
    path = root / "state/config.json"
    parked = root / "snapshot.json"
    path.rename(parked)
    path.symlink_to(parked)
    with pytest.raises(PlanError, match="redirected"):
        active_config.read_current_config(root, installation=installation)


def test_git_snapshot_publish_checks_previous_fingerprint(git_snapshot):
    root, _, _, plan, installation, package = git_snapshot
    first = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    active_config.publish_current_config(first, installation=installation, expected_previous=None)
    second = active_config.snapshot_from_plan(replace(plan, revision="b" * 40), installation, "b" * 40)
    with pytest.raises(PlanError, match="changed before commit"):
        active_config.publish_current_config(second, installation=installation, expected_previous=None)
    assert active_config.read_current_config(root, installation=installation) == first
    active_config.publish_current_config(second, installation=installation,
                                         expected_previous=first["fingerprint"])
    assert active_config.read_current_config(root, installation=installation) == second


@pytest.mark.parametrize("destination", ["state/owner/grants.json", "runtime/bots/worker/memory/notes",
                                         "runtime/bots/worker/projects/repo/file", "runtime/bots/worker/data/private"])
def test_git_snapshot_ownership_cannot_include_private_mutable_files(git_snapshot, destination):
    root, _, _, plan, installation, package = git_snapshot
    from claudlobby.config_plan import ConfigChange
    bad = replace(plan, changes=(*plan.changes, ConfigChange(
        str(root / destination), {"node": {"kind": "absent"}},
        {"kind": "file", "mode": 0o600, "sha256": "0" * 64})))
    with pytest.raises(PlanError, match="escapes generated"):
        active_config.snapshot_from_plan(bad, installation, package.source_revision)


def test_git_read_stamp_ignores_historical_selection_and_detects_config_change(git_snapshot, monkeypatch):
    from claudlobby.command_result import CommandFailure
    root, _, _, plan, installation, package = git_snapshot
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    monkeypatch.setattr(activation_state, "read_selection", lambda *_: pytest.fail("historical selection read"))
    stamp = active_config.runtime_read_stamp(root, package=package)
    assert stamp.release_id is None and stamp.cursor_scope == stamp.provenance
    assert stamp.provenance == {"source_revision": package.source_revision, "config_fingerprint": snapshot["fingerprint"]}
    stamp.check(root, package=package)
    changed = deepcopy(snapshot)
    changed["identities"] = None
    changed["fleets"]["example"]["fleet"] += "\n# new reviewed configuration epoch\n"
    changed["fingerprint"] = active_config._fingerprint(changed)
    active_config.publish_current_config(changed, installation=installation, expected_previous=snapshot["fingerprint"])
    with pytest.raises(CommandFailure, match="changed"):
        stamp.check(root, package=package)


def test_unmanaged_read_stamp_never_uses_historical_selection(frozen, monkeypatch):
    root, _, _, _, package = frozen
    monkeypatch.setattr(activation_state,"read_selection",lambda *_:pytest.fail("historical selection read"))
    with pytest.raises(PlanError,match="managed Git installation"):
        active_config.runtime_read_stamp(root,package=replace(package,installation=None))


@pytest.fixture
def no_team(tmp_path):
    """A committed plan for a computer with no team: host resources only."""
    root = tmp_path / "data"
    root.mkdir()
    installation = Installation(tmp_path / "installation", root)
    package = replace(source_package(), installation=installation, source_revision="a" * 40,
                      artifact_id="", content_sha256="")
    builder = ConfigPlanBuilder(root, fleets=(), effects={"fleet_manifests": {}, "fleet_sources": {}, "units": []})
    builder.file(root / "runtime/_host/bot-handles", b"", mode=0o644)
    builder.tree(root / "runtime/_host/timers", {"claudlobby-plane-daemon.service": (b"[Service]\n", 0o644)})
    plan = builder.freeze(package.source_revision)
    return root, plan, installation, package


def test_a_configuration_with_no_team_commits_and_reads(no_team):
    root, plan, installation, package = no_team
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    assert snapshot["fleets"] == {} and snapshot["identities"] is None
    active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    assert active_config.read_current_config(root, installation=installation,
                                             revision=package.source_revision) == snapshot
    assert active_config.runtime_read_stamp(root, package=package).config_fingerprint == snapshot["fingerprint"]
    # No team to select, and no team that a read could name.
    with pytest.raises(PlanError, match="select --fleet"):
        active_config.load_active_context(root, None, package=package)
    with pytest.raises(PlanError, match="no selected frozen fleet"):
        active_config.load_active_context(root, "example", package=package)


@pytest.mark.parametrize("fleets", [None, [], "example"])
def test_a_configuration_whose_fleet_table_is_not_a_table_is_refused(no_team, fleets):
    root, plan, installation, package = no_team
    snapshot = active_config.snapshot_from_plan(plan, installation, package.source_revision)
    snapshot["fleets"] = fleets
    snapshot["fingerprint"] = active_config._fingerprint(snapshot)
    with pytest.raises(PlanError, match="no frozen fleet table"):
        active_config.publish_current_config(snapshot, installation=installation, expected_previous=None)
    assert not (root / "state/config.json").exists()


def test_a_configuration_with_no_team_owns_no_team_output(no_team):
    root, plan, installation, package = no_team
    from claudlobby.config_plan import ConfigChange
    bad = replace(plan, changes=(*plan.changes, ConfigChange(
        str(root / "runtime/bots/worker/bot.conf"), {"node": {"kind": "absent"}},
        {"kind": "file", "mode": 0o600, "sha256": "0" * 64})))
    with pytest.raises(PlanError, match="escapes generated"):
        active_config.snapshot_from_plan(bad, installation, package.source_revision)


def test_an_empty_roster_binds_no_identities_and_scans_nothing(no_team, monkeypatch):
    from claudlobby.plane import registry_emit
    root, plan, installation, package = no_team
    render = RenderedConfiguration(plan.directory, root, package.source_revision, plan.fleets,
                                   plan.inputs, plan.changes, plan.effects)
    monkeypatch.setattr(registry_emit, "run_generate_scan", lambda *_args, **_kwargs: pytest.fail("scan"))
    monkeypatch.setattr(operation_context, "bind_task_context", lambda *_args, **_kwargs: pytest.fail("bind"))
    assert activation_identity.scan_registry(render, package=package) == []
    assert activation_identity.identity_bindings_from_registry(render, [], package=package) is None
    assert activation_identity.read_registry_identity_bindings(render, package=package) is None
    with pytest.raises(activation_state.ActivationError, match="do not cover"):
        activation_identity.identity_bindings_from_registry(render, [{"fleet": "example", "bindings": {}}],
                                                            package=package)
    with pytest.raises(activation_state.ActivationError, match="managed Git installation"):
        activation_identity.identity_bindings_from_registry(render, [], package=replace(package, installation=None))


def _project_plan(plan, package, policy_sha256):
    contexts = {name: active_config.context_from_plan(plan, name, package=package) for name in plan.fleets}
    return evidence._settings_projection(
        contexts, fleets=plan.fleets, source_revision=plan.revision, policy_sha256=policy_sha256)


@pytest.fixture
def trial(frozen, monkeypatch):
    """Synthetic evidence only. The ordinary render and publication stay legacy."""
    root, manifest, projects, _, package = frozen
    # The pure renderer fixture has no installed Git checkout. Real Git
    # preflight runs in the independent interpreter test below.
    monkeypatch.setattr(evidence, "checkout_revision", lambda path, *, clean: package.source_revision)
    document = json.loads(manifest.read_text())
    del document["fleet"]["system_defaults"]
    manifest.write_text(json.dumps(document))
    plan = _fleet_builder(root, manifest, projects).freeze(package.source_revision)
    _commit(plan, package)
    legacy = active_config.read_current_config(root, installation=package.installation)
    projection = _project_plan(plan, package, "c" * 64)
    extended = {**legacy, "settings_evidence": {
        "schema": "schedule-trial/2", "revision": plan.revision,
        "render_fingerprint": plan.fingerprint, "schedules_sha256": projection.schedules_sha256,
        "policy_sha256": projection.policy_sha256}}
    extended["fingerprint"] = active_config._fingerprint(extended)
    expected = evidence._Generation("trial", plan.revision, extended["fingerprint"], plan.fingerprint)
    return package, legacy, extended, expected


def _read_trial(snapshot, package, expected):
    return evidence._read_evidence(json.dumps(snapshot).encode(), package.installation, expected=expected)


def test_trial_requires_independent_generation_after_strip_and_rehash(trial):
    package, legacy, extended, expected = trial
    old = evidence._Generation("legacy", expected.revision, legacy["fingerprint"])
    before = _read_trial(legacy, package, old)
    after = _read_trial(extended, package, expected)
    assert evidence._compare_evidence(before, after) == {
        "schedules": "unknown", "policy": "unknown", "models": "unknown",
        "effort": "unknown", "permission_mode": "unknown"}
    with pytest.raises(PlanError):
        active_config._validate_snapshot(extended, package.installation)
    with pytest.raises(PlanError):
        _read_trial(extended, package, replace(old, fingerprint=expected.fingerprint))
    stripped = dict(extended)
    del stripped["settings_evidence"]
    with pytest.raises(PlanError):
        _read_trial(stripped, package, expected)
    stripped["fingerprint"] = active_config._fingerprint(stripped)
    assert stripped == legacy
    active_config._validate_snapshot(stripped, package.installation)
    # Even with a matching checksum, a required proof cannot disappear.
    with pytest.raises(PlanError):
        _read_trial(stripped, package, replace(expected, fingerprint=stripped["fingerprint"]))


@pytest.mark.parametrize("patch", [
    {"schema": "schedule-trial/1"}, {"schema": "schedule-trial/3"},
    {"revision": "b" * 40}, {"render_fingerprint": "d" * 64},
    {"schedules_sha256": None}, {"policy_sha256": "invalid"}, {"models_sha256": "c" * 64},
    {"effort_sha256": "c" * 64}, {"permission_mode_sha256": "c" * 64}, {"other": "private-sentinel"},
    {"schema": True}, {"schedules_sha256": 1}, {"policy_sha256": False},
])
def test_trial_refuses_invalid_evidence_even_when_rehashed(trial, patch):
    package, _, extended, expected = trial
    extended["settings_evidence"].update(patch)
    extended["fingerprint"] = active_config._fingerprint(extended)
    with pytest.raises(PlanError, match="expected generation") as refusal:
        _read_trial(extended, package, replace(expected, fingerprint=extended["fingerprint"]))
    assert "private-sentinel" not in str(refusal.value)


def test_trial_checks_base_and_complete_fingerprint(trial):
    package, _, extended, expected = trial
    for wrong in (replace(expected, kind="unknown"), replace(expected, revision=None),
                  replace(expected, fingerprint="f" * 64), replace(expected, render_fingerprint=None)):
        with pytest.raises(PlanError):
            _read_trial(extended, package, wrong)
    duplicate = b'{"schema":1,' + json.dumps(extended).encode()[1:]
    with pytest.raises(PlanError):
        evidence._read_evidence(duplicate, package.installation, expected=expected)
    extended["settings_evidence"]["policy_sha256"] = "f" * 64
    with pytest.raises(PlanError):
        _read_trial(extended, package, expected)
    extended["fingerprint"] = active_config._fingerprint(extended)
    with pytest.raises(PlanError):
        _read_trial(extended, package, expected)
    for patch in ({"unknown": 1}, {"schema": True}, {"revision": "b" * 40},
                  {"identities": {}}, {"owned_outputs": None}):
        bad = {**extended, **patch}
        bad["fingerprint"] = active_config._fingerprint(bad)
        with pytest.raises(PlanError):
            _read_trial(bad, package, replace(expected, fingerprint=bad["fingerprint"]))


def test_trial_refuses_missing_package_defaults_without_exposing_paths(trial, monkeypatch):
    package, legacy, extended, expected = trial
    old = evidence._Generation("legacy", expected.revision, legacy["fingerprint"])
    load_defaults = config._load_system_defaults
    monkeypatch.setattr(config, "_resolve_system_yaml", lambda directory: None)
    monkeypatch.setattr(config, "_load_system_defaults", lambda: load_defaults(_cache={}))
    for snapshot, generation in ((legacy, old), (extended, expected)):
        with pytest.raises(PlanError, match="expected generation") as refusal:
            _read_trial(snapshot, package, generation)
        assert "system.yaml" not in str(refusal.value)


@pytest.mark.parametrize("job, field, value, schedules", [
    pytest.param("keepalive", "interval", None, "changed", id="interval"),
    pytest.param(None, "pulse_interval", None, "changed", id="referenced"),
    pytest.param("reload-fleet", "schedule", "*-*-* 13:00:00", "changed", id="calendar"),
    pytest.param("manager-checkin", "enroll", True, "changed", id="enroll"),
    pytest.param("keepalive", "unrecognized_option", True, "unknown", id="unsupported"),
    pytest.param("keepalive", "script", "private-sentinel", "same", id="command"),
    pytest.param("keepalive", "interval", True, "unknown", id="boolean_interval"),
    pytest.param("manager-checkin", "enroll", 0, "unknown", id="numeric_enroll"),
])
def test_trial_compares_renderer_schedules_from_identical_frozen_bytes(
        trial, monkeypatch, job, field, value, schedules):
    package, legacy, extended, expected = trial
    root = package.installation.data_root
    plan = read_rendered(root, expected.render_fingerprint)
    candidate = deepcopy(config._load_system_defaults())
    defaults = candidate["defaults"]
    section = defaults["observability"] if job is None else defaults["jobs"][job]
    section[field] = section[field] + 60 if value is None else value

    # Simulate a different package. Read the predecessor *after* changing
    # defaults so recomputing both projections here would fail this test.
    monkeypatch.setattr(config, "_load_system_defaults", lambda: candidate)
    before = _read_trial(extended, package, expected)
    after = _project_plan(plan, package, before.policy_sha256)
    assert evidence._compare_evidence(before, after) == {
        "schedules": schedules, "policy": "same", "models": "unknown",
        "effort": "unknown", "permission_mode": "unknown"}
    assert (root / "fleet.yaml").read_text() == legacy["fleets"]["example"]["fleet"]
    assert active_config.read_current_config(root, installation=package.installation) == legacy


def test_trial_distinguishes_missing_and_changed_policy(trial):
    package, _, extended, expected = trial
    before = _read_trial(extended, package, expected)
    plan = read_rendered(package.installation.data_root, expected.render_fingerprint)
    for digest, result in ((None, "unknown"), ("d" * 64, "changed"), ("c" * 64, "same")):
        after = _project_plan(plan, package, digest)
        assert evidence._compare_evidence(before, after) == {
            "schedules": "same", "policy": result, "models": "unknown",
            "effort": "unknown", "permission_mode": "unknown"}


def test_trial_never_equates_invalid_digest_types():
    before = evidence._Projection(True, 0, 1, False, True)
    after = evidence._Projection(1, False, True, 0, 1)
    assert evidence._compare_evidence(before, after) == {
        "schedules": "unknown", "policy": "unknown", "models": "unknown",
        "effort": "unknown", "permission_mode": "unknown"}


def test_trial_requires_every_fleet_even_when_no_contexts_are_returned(trial):
    package, _, _, expected = trial
    plan = read_rendered(package.installation.data_root, expected.render_fingerprint)
    contexts = {"example": active_config.context_from_plan(plan, "example", package=package)}

    def project(rows, fleets):
        return evidence._settings_projection(
            rows, fleets=fleets, source_revision=plan.revision, policy_sha256="c" * 64)

    unknown = evidence._Projection(None, None)
    assert project(contexts, plan.fleets).schedules_sha256 is not None
    assert project({}, ("example",)) == unknown
    assert project(contexts, ("example", "second")) == unknown
    assert project(contexts, ("example", "example")) == unknown
    assert project(contexts, ()) == unknown
    assert project(contexts, ("second",)) == unknown
    assert project({"example": None}, plan.fleets) == unknown
    assert project({}, ()).schedules_sha256 is not None


@pytest.mark.parametrize("interval", [None, 600])
def test_trial_pulse_fallback_requires_observability_opt_out(interval):
    job = {"interval_from": "observability.pulse_interval"}
    if interval:
        job["interval"] = interval
    result = evidence._job_schedule(job, {}, observability=False)
    assert result["schedule"]["seconds"] == (interval or 300)
    with pytest.raises(ValueError):
        evidence._job_schedule(job, {}, observability=True)
    with pytest.raises(ValueError):
        evidence._job_schedule(job, {"observability": {"pulse_interval": False}}, observability=False)


def test_trial_refuses_a_package_label_from_another_renderer(trial):
    package, _, _, expected = trial
    plan = read_rendered(package.installation.data_root, expected.render_fingerprint)
    # The context accepts an explicit package, but its parser is still the
    # executing module. A different package's metadata cannot prove its defaults.
    for wrong in (replace(package, source_revision="b" * 40),
                  replace(package, system_yaml=package.installation.source / "claudlobby/system.yaml"),
                  replace(package, installation=None)):
        assert _project_plan(plan, wrong, "c" * 64) == evidence._Projection(None, None)


@pytest.mark.parametrize("change,result", [
    ("singleton", "changed"), ("briefing", "unknown"), ("sweep", "unknown"),
])
def test_trial_detects_changes_outside_the_merged_job_table(trial, change, result):
    package, legacy, extended, expected = trial
    item = legacy["fleets"]["example"]
    data = json.loads(item["fleet"])
    fleet = data["fleet"]
    if change == "singleton":
        del fleet["bots"]["worker"]
    elif change == "briefing":
        fleet["bots"]["worker"]["briefing"] = {"slots": {"morning": "*-*-* 08:30:00"}}
    else:
        fleet["sweep"] = {"owner_bot": "worker", "repos": ["owner/repo"]}
    context = active_config.snapshot_context(
        package.installation.data_root, "example", dict(item, fleet=json.dumps(data)), bot=None, package=package)
    before = _read_trial(extended, package, expected)
    after = evidence._settings_projection(
        {"example": context}, fleets=("example",), source_revision=expected.revision,
        policy_sha256=before.policy_sha256)
    assert evidence._compare_evidence(before, after) == {
        "schedules": result, "policy": "same", "models": "unknown",
        "effort": "unknown", "permission_mode": "unknown"}


@pytest.mark.parametrize("override", [
    {"model": None}, {"model": True}, {"model": "default"}, {"model": "private-sentinel"},
    {"model": "sonnet[1m]"},
    {"agent_cli": "codex"}, {"extra_flags": ["--model=opus"]}, {"env": {"CLAUDE_FLAGS": "private-sentinel"}},
    {"secret_files": {"CLAUDE_FLAGS": "private-sentinel"}},
    {"channels": ["plugin:sample --model=opus"]}, {"channels": ["plugin:sample'"]},
    {"channels": ["=sample"]},
])
def test_trial_requires_a_known_model_selector_for_every_bot(trial, override):
    package, legacy, _, expected = trial
    item = legacy["fleets"]["example"]
    doc = json.loads(item["fleet"])
    doc["fleet"]["defaults"] = {"model": "sonnet"}
    doc["fleet"]["bots"]["worker"].update(override)
    context = active_config.snapshot_context(
        package.installation.data_root, "example", dict(item, fleet=json.dumps(doc)), bot=None, package=package)
    projection = evidence._settings_projection(
        {"example": context}, fleets=("example",), source_revision=expected.revision, policy_sha256=None)
    assert projection.models_sha256 is None
    assert projection.schedules_sha256 is not None


@pytest.mark.parametrize("override,model,effort", [
    ({"effort": "high"}, "same", "same"),
    ({"effort": "max"}, "same", "changed"),
    ({"effort": None}, "same", "unknown"),
    ({"model": None}, "unknown", "same"),
    ({"model": "haiku"}, "changed", "same"),
    ({"model": "sonnet --"}, "unknown", "unknown"),
    ({"extra_flags": ["--effort=low"]}, "unknown", "unknown"),
])
def test_trial_compares_effort_independently_of_model(trial, override, model, effort):
    package, legacy, _, expected = trial
    item = legacy["fleets"]["example"]
    doc = json.loads(item["fleet"])
    doc["fleet"]["defaults"] = {"model": "sonnet", "effort": "high"}

    def project():
        context = active_config.snapshot_context(
            package.installation.data_root, "example", dict(item, fleet=json.dumps(doc)), bot=None, package=package)
        return evidence._settings_projection(
            {"example": context}, fleets=("example",), source_revision=expected.revision, policy_sha256=None)

    before = project()
    doc["fleet"]["bots"]["worker"].update(override)
    result = evidence._compare_evidence(before, project())
    assert (result["models"], result["effort"]) == (model, effort)


def test_trial_compares_emitted_permission_mode(trial):
    package, legacy, _, expected = trial
    item = legacy["fleets"]["example"]

    def project(defaults, **worker):
        doc = json.loads(item["fleet"])
        fleet = doc["fleet"]
        fleet["defaults"] = defaults
        fleet["bots"]["manager"]["permission_mode"] = "acceptEdits"
        fleet["bots"]["worker"].update(worker)
        context = active_config.snapshot_context(
            package.installation.data_root, "example", dict(item, fleet=json.dumps(doc)), bot=None, package=package)
        return evidence._settings_projection(
            {"example": context}, fleets=("example",), source_revision=expected.revision, policy_sha256=None)

    def compare(before, after):
        return evidence._compare_evidence(before, after)["permission_mode"]

    fallback = project({})
    mode = {"permission_mode": "plan"}
    skip = {"dangerously_skip_permissions": True}
    assert compare(fallback, project(mode)) == "changed"
    assert compare(fallback, project(mode, permission_mode="acceptEdits")) == "same"
    assert compare(project(mode), project(mode, **skip)) == "same"
    assert compare(fallback, project(skip, dangerously_skip_permissions=False)) == "same"
    assert compare(fallback, project(skip)) == "changed"
    assert compare(project(skip), project({}, **skip)) == "same"
    assert compare(project(skip), project(skip, permission_mode="bypassPermissions")) == "changed"
    assert compare(fallback, project({}, extra_flags=["--permission-mode=plan"])) == "unknown"
    assert compare(fallback, project({}, env={"CLAUDE_FLAGS": "private-sentinel"})) == "unknown"


@pytest.mark.parametrize("flags,verdict", [
    (["--permission-mode plan"], "changed"),
    (["--permission-mode default"], "changed"),
    ([], "unknown"),
    (["--permission-mode unsupported"], "unknown"),
    (["--permission-mode=plan"], "unknown"),
    (["--permission-mode plan", "--permission-mode plan"], "unknown"),
    (["--dangerously-skip-permissions=true"], "unknown"),
    (["--permission-mode plan", "--dangerously-skip-permissions"], "unknown"),
    (["--dangerously-skip-permissions", "--dangerously-skip-permissions"], "unknown"),
    (["--dangerously-skip-permissions false"], "unknown"),
    (["--remote-control --permission-mode plan"], "unknown"),
])
def test_trial_requires_one_literal_permission_selector(trial, monkeypatch, flags, verdict):
    package, _, _, expected = trial
    plan = read_rendered(package.installation.data_root, expected.render_fingerprint)
    before = _project_plan(plan, package, None)
    emit = evidence._claude_flags
    monkeypatch.setattr(evidence, "_claude_flags", lambda bot: flags if bot.bot_id == "worker" else emit(bot))
    result = evidence._compare_evidence(before, _project_plan(plan, package, None))
    assert result["permission_mode"] == verdict
    assert result["policy"] == "unknown"


def test_trial_compares_overridden_and_inherited_defaults_across_installed_revisions(frozen):
    """Each revision uses its own uncached package parser. Models inherit from fleet defaults."""
    import yaml
    from claudlobby.canary_fixture import install_fixture
    from tests.no_team_start import _commit as commit_source
    from tests.test_package_resources import _run

    root, manifest, _, _, package = frozen
    installation = package.installation
    install_fixture(installation, package, package.system_yaml.parent, package.seeds / "requirements-runtime.lock")
    doc = json.loads(manifest.read_text())
    del doc["fleet"]["system_defaults"]
    doc["fleet"]["defaults"] = {"model": "sonnet", "jobs": {"keepalive": {"interval": 120}}}
    doc["fleet"]["bots"]["manager"]["model"] = "opus"
    read = """
from dataclasses import asdict, replace
from pathlib import Path
import json, sys
sys.path.insert(0, sys.argv[1])
from claudlobby.active_config import snapshot_context
from claudlobby.config_evidence import _settings_projection
from claudlobby.installation import read_installation
from claudlobby.resources import get_resources
installation = read_installation(Path(sys.argv[2]))
package = replace(get_resources(installation=installation), source_revision=sys.argv[4])
context = snapshot_context(installation.data_root, "example", json.loads(sys.argv[3]), bot=None, package=package)
print(json.dumps(asdict(_settings_projection(
    {"example": context}, fleets=("example",), source_revision=sys.argv[4], policy_sha256=None))))
"""

    def project(revision):
        item = json.dumps({"fleet": json.dumps(doc), "manifest": str(manifest), "projects": None})
        out = _run([installation.environment / "bin/python", "-I", "-B", "-c", read,
                    installation.source, installation.directory, item, revision], root)
        return evidence._Projection(**json.loads(out))

    original = commit_source(installation, "Original defaults")
    first = project(original)
    system = installation.source / "claudlobby/system.yaml"
    candidate = yaml.safe_load(system.read_text())
    candidate["defaults"]["jobs"]["keepalive"]["interval"] += 30
    system.write_text(yaml.safe_dump(candidate))
    overridden = project(commit_source(installation, "Only the overridden interval changed"))
    candidate["defaults"]["observability"]["pulse_interval"] += 60
    system.write_text(yaml.safe_dump(candidate))
    current = commit_source(installation, "The inherited interval changed")
    inherited = project(current)
    assert evidence._compare_evidence(first, overridden) == {
        "schedules": "same", "policy": "unknown", "models": "same",
        "effort": "unknown", "permission_mode": "same"}
    assert evidence._compare_evidence(first, inherited) == {
        "schedules": "changed", "policy": "unknown", "models": "same",
        "effort": "unknown", "permission_mode": "same"}

    # Only the worker inherits the model. Pinning its old selector preserves the original choices.
    doc["fleet"]["defaults"]["model"] = "haiku"
    assert evidence._compare_evidence(first, project(current))["models"] == "changed"
    doc["fleet"]["bots"]["worker"]["model"] = "sonnet"
    assert evidence._compare_evidence(first, project(current))["models"] == "same"
    # Same declarations and parser, but this candidate emits a different selector.
    renderer = installation.source / "claudlobby/composer.py"
    source = renderer.read_text()
    renderer.write_text(source.replace('flags.append(f"--model {bot.model}")', 'flags.append("--model haiku")'))
    current = commit_source(installation, "Only the renderer changed")
    assert evidence._compare_evidence(first, project(current))["models"] == "changed"

    # Keep the original selector and add a competing one or unsupported shell syntax.
    for extra, permission in (
            ("--model=haiku", "same"), ("--model haiku", "same"),
            ("'--model' haiku", "unknown"), ("--effort\tmax", "unknown"),
            ("--remote-control --model=haiku", "same"), ("--remote-control --model haiku", "same")):
        renderer.write_text(source.replace("flags.extend(bot.extra_flags)", f"flags.append({extra!r})"))
        current = commit_source(installation, "Renderer emits ambiguous flags")
        assert evidence._compare_evidence(inherited, project(current)) == {
            "schedules": "same", "policy": "unknown", "models": "unknown",
            "effort": "unknown", "permission_mode": permission}

    # Only the worker inherits effort. Its emitted selector can also change with identical declarations.
    doc["fleet"]["defaults"]["effort"] = "high"
    doc["fleet"]["bots"]["manager"]["effort"] = "max"
    renderer.write_text(source)
    current = commit_source(installation, "Restore original renderer")
    baseline = project(current)
    doc["fleet"]["defaults"]["effort"] = "medium"
    assert evidence._compare_evidence(baseline, project(current))["effort"] == "changed"
    doc["fleet"]["bots"]["worker"]["effort"] = "high"
    assert evidence._compare_evidence(baseline, project(current))["effort"] == "same"
    for emitted, verdict in (("--effort low", "changed"), ("--effort invalid", "unknown"),
                             ("--effort high --effort=low", "unknown")):
        renderer.write_text(source.replace('flags.append(f"--effort {bot.effort}")', f"flags.append({emitted!r})"))
        current = commit_source(installation, "Only the rendered effort changed")
        result = evidence._compare_evidence(baseline, project(current))
        assert (result["models"], result["effort"]) == ("same", verdict)

    # A retained snapshot describes the old revision at the same install path.
    # Its label must not let the new parser vouch for the old defaults.
    assert project(original) == evidence._Projection(None, None)
    system.write_text(system.read_text() + "\n# uncommitted change\n")
    assert project(current) == evidence._Projection(None, None)
    assert not (root / "state/config.json").exists()
