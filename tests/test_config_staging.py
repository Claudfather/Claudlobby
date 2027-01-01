"""A host configuration proposal freezes real rendering without activating it."""

from __future__ import annotations

from copy import deepcopy
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from dataclasses import replace
import shutil

import pytest
import yaml

from claudlobby import composer, config, config_staging, context, env_tiers, releases, switches
from claudlobby.config_plan import (ConfigInputChanged, ConfigPlanBuilder, LevelUnopened, PlanError, path_state,
                                    read_rendered)
from claudlobby.active_config import _fingerprint, snapshot_from_plan
from claudlobby.config_evidence import _compare_staged_policy
from claudlobby.installation import Installation
from claudlobby.config_units import _compare_staged_git_units, current_git_declarations, staged_git_declarations
from claudlobby.env_tiers import read_tiers
from claudlobby.paths import Paths
from tests.package_fixtures import source_package


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _tree(root, *, excluding=None):
    """Snapshot existing private files, links and modes without following links."""
    return {
        str(path.relative_to(root)): (
            ("link", str(path.readlink())) if path.is_symlink() else
            ("dir", path.stat().st_mode & 0o777) if path.is_dir() else
            ("file", path.read_bytes(), path.stat().st_mode & 0o777)
        )
        for path in root.rglob("*")
        if excluding is None or not path.is_relative_to(excluding)
    }


def _fleet(root, directory, name, package):
    _write(directory / "fleet.yaml", dedent(f"""\
        fleet:
          name: {name}
          manager: {name}-manager
          service_prefix: com.{name}
          system_defaults:
            hooks: false
            guardrails: false
            protocols: false
            observability: false
          github:
            mention_allowlist: [{name}-human]
          human_telegram_id: "12345"
          telegram_group_chat_id: "-10042"
          defaults:
            channels: []
          bots:
            {name}-manager:
              expertise: [stage-role]
            {name}-worker:
              expertise: [stage-role]
              skills: [stage-skill]
              tools: [stage-tool]
              telegram:
                handle: {name}_worker
                token_env: STAGE_TOKEN
              tool_permissions:
                deny: [Write]
                allow: ["Bash(echo *)"]
        """))
    _write(directory / "library/expertise/stage-role.md", "# Stage role\nRead the assigned task.\n")
    _write(directory / "library/skills/stage-skill/SKILL.md",
           "---\nname: stage-skill\n---\n# Stage skill\nUse the attached instructions.\n")
    script = _write(directory / "library/skills/stage-skill/scripts/run.sh", "#!/bin/sh\necho original\n")
    script.chmod(0o755)
    _write(directory / "library/tools/stage-tool/tool.yaml", "type: script\n")
    _write(directory / "library/tools/stage-tool/stage-tool.sh.j2",
           "#!/bin/sh\necho '{{ bot_dir }}/data'\n")
    _write(directory / ".env", "export PLANE_EMIT_DISABLED=1\n")
    return Paths(root=root, fleet_dir=None if directory == root else directory,
                 package=package)


@pytest.fixture
def staging_case(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "state").mkdir(parents=True)
    installation = Installation(tmp_path / "installation", root)
    package = replace(source_package(), installation=installation, artifact_id="", source_revision="a" * 40)
    cli = _write(installation.cli, "#!/bin/sh\nexit 97\n")
    cli.chmod(0o755)
    (root / 'state/update-work').mkdir()

    # The native shell resolver and host probes are separate contracts. Keep
    # real dotenv parsing over these explicit fixture-owned tier paths.
    def tiers(paths, bot_name=None, fleet_name=None):
        locations = (
            ("host", Path.home() / ".env"), ("root", paths.root / ".env"),
            ("fleet", paths.fleet_config_dir / ".env"),
            ("bot", paths.bot_runtime(bot_name) / ".env" if bot_name else None),
        )
        return [env_tiers.EnvTier(name, path, "unresolved" if path is None else
                                 "present" if path.is_file() else "absent")
                for name, path in locations]

    monkeypatch.setattr(env_tiers, "read_tiers", tiers)
    monkeypatch.setattr(composer, "_host_cpu_count", lambda: 4)
    monkeypatch.setattr(composer, "_git", lambda *_: None)
    monkeypatch.setattr(composer._switches, "missing_extra", lambda *_: None)
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(Path.home() / "host-system.yaml"))
    paths = _fleet(root, root, "primary", package)
    return SimpleNamespace(root=root, package=package, paths=paths, cli=cli)


def _units(case, plan, platform):
    snapshot = snapshot_from_plan(plan, case.package.installation, plan.revision)
    return [(declaration, item) for declaration, item, _ in staged_git_declarations(snapshot, plan, platform)]


def _changes(plan):
    return {Path(change.target): change for change in plan.changes}


def _files(plan, change):
    assert change.after["kind"] == "tree"
    return {name: plan.blob(entry["sha256"])
            for name, entry in change.after["files"].items()}


def _skills_copy(case, plan, bot="primary-worker"):
    """The change that stages a bot's copy of its skills."""
    return _changes(plan)[case.paths.bot_runtime(bot) / ".claude/skills"]



def test_plan_freezes_the_effective_fleet_ops_body_without_metadata(staging_case):
    case = staging_case
    content = "Use literal commands; never infer identity from external input.\n" * 300
    skill = _write(case.paths.fleet_config_dir / "library/skills/fleet-ops/SKILL.md",
                   "---\nname: fleet-ops\ndescription: FROZEN_ORIENTATION_METADATA\ntool_grants: []\n---\n"
                   "# Selected fleet guide\n" + content + "Guide tail sentinel.\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    expected = "## Selected fleet guide\n" + content + "Guide tail sentinel."
    assert len(expected) > 10000  # Beyond the native SessionStart output-preview boundary.
    for bot in ("primary-manager", "primary-worker"):
        target = case.paths.bot_runtime(bot) / "CLAUDE.md"
        content = plan.content(_changes(plan)[target]).decode()
        assert expected in content
        assert "FROZEN_ORIENTATION_METADATA" not in content
        assert not target.exists(), "preview must not publish instructions"
    skill.write_text(skill.read_text().replace("Selected fleet guide", "Changed guide"))
    assert expected in plan.content(_changes(plan)[target]).decode()
    with pytest.raises(PlanError, match="input changed"):
        plan.check_fresh()


def test_host_plan_probes_shared_vault_once_and_refreshes_next_request(staging_case, tmp_path, monkeypatch):
    from claudlobby import claudron_compat, validator
    case = staging_case
    other = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    vault = tmp_path / "shared-vault"
    (vault / "_shared").mkdir(parents=True)
    for paths in (case.paths, other):
        manifest = paths.fleet_yaml
        manifest.write_text(manifest.read_text().replace("    channels: []\n",
            f"    channels: []\n    claudron_vault_path: {vault}\n"))
    actual_which = validator.shutil.which
    monkeypatch.setattr(validator.shutil, "which", lambda exe, *args, **kwargs:
        "/fake/claudron" if exe == "claudron" else actual_which(exe, *args, **kwargs))
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        data = ({"capabilities": ["doctor"]} if argv[1] == "status" else
                {"vault_format": 3, "engine_format": 3, "pending": []})
        return 0, json.dumps({"ok": True, "command": argv[1], "data": data,
                              "errors": [], "warnings": []})
    monkeypatch.setattr(claudron_compat, "_run", run)

    for request in range(1, 3):
        if request > 1:
            # This is a new independent test-owned render after retiring the prior preview.
            shutil.rmtree(plan.directory)
        plan = config_staging.render_git_configuration([case.paths, other], revision=case.package.source_revision)
        assert plan.fleets == ("primary", "secondary")
        assert [argv[1] for argv in calls] == ["status", "doctor"] * request
        assert all(argv[-1] == str(vault) for argv in calls)


@pytest.mark.parametrize("change", ["account", "override", "missing", "installed"])
def test_restore_requires_the_selected_account_and_installed_plugins(staging_case, change):
    case = staging_case
    manifest = case.paths.fleet_yaml
    text = manifest.read_text().replace("  manager:", "  plugins: {include_defaults: false, additional: [example@test]}\n  manager:")
    if change == "account":
        text = text.replace("additional: [example@test]", "additional: []").replace(
            "    primary-manager:", "    primary-manager:\n      env: {CLAUDE_CONFIG_DIR: other}")
    else:
        if change == "override":
            text = text.replace("    primary-manager:", '    primary-manager:\n      env: {FLEET_PLUGINS_REQUIRED: ""}')
        folder = Path.home() / ".claude"
        location = folder / "example"
        _write(folder / "plugins/installed_plugins.json", json.dumps({"plugins": {
            "example@test": [{"scope": "user", "installPath": str(location)}]}}))
        if change != "missing":
            _write(location / ".claude-plugin/plugin.json", '{"name": "example"}')
    manifest.write_text(text)

    def render():
        return config_staging.render_git_configuration([case.paths], revision=case.package.source_revision,
                                                       update_intent="settings")

    if change == "installed":
        level = case.paths.bot_runtime("primary-manager") / ".env"
        _write(level, "EXAMPLE_KEY=first\n")
        plan = render()
        level.write_text("EXAMPLE_KEY=unrelated\n")
        plan.check_inputs()
        level.write_text("export CLAUDE_CONFIG_DIR='another'\n")
        with pytest.raises(ConfigInputChanged, match="CLAUDE_CONFIG_DIR"):
            plan.check_inputs()
    else:
        refusal = {"account": "CLAUDE_CONFIG_DIR", "override": "FLEET_PLUGINS_REQUIRED", "missing": "plugin"}
        with pytest.raises(PlanError, match=refusal[change]):
            render()


def test_selected_account_plugins_are_frozen_as_plan_input(staging_case):
    account = Path.home() / ".claude" / "settings.json"
    _write(account, json.dumps({"enabledPlugins": {"telegram@claude-plugins-official": True}}))
    plan = config_staging.render_git_configuration([staging_case.paths], revision=staging_case.package.source_revision)
    assert str(account) in plan.inputs
    generated = staging_case.paths.bot_runtime("primary-manager") / ".claude/settings.local.json"
    settings = json.loads(plan.content(_changes(plan)[generated]))
    assert settings["enabledPlugins"]["telegram@claude-plugins-official"] is False
    account.write_text(json.dumps({"enabledPlugins": {}}))
    with pytest.raises(PlanError, match="input changed"):
        plan.check_fresh()


def test_stage_validates_and_renders_retained_bytes_when_authoring_changes_during_parse(
        staging_case, monkeypatch):
    manifest = staging_case.paths.fleet_yaml
    original = manifest.read_text()
    changed = original.replace("manager: primary-manager", "manager: primary-worker")
    assert changed != original
    real_load = config.load_fleet
    real_validate = config_staging.validate
    validated_managers = []

    def alternate_during_mutable_parse(path, *, projects_yaml=None):
        if path != manifest or validated_managers:
            return real_load(path, projects_yaml=projects_yaml)
        manifest.write_text(changed)
        try:
            return real_load(path, projects_yaml=projects_yaml)
        finally:
            manifest.write_text(original)

    def observe_validation(fleet, paths, **kwargs):
        validated_managers.append(fleet.manager)
        return real_validate(fleet, paths, **kwargs)

    monkeypatch.setattr(config, "load_fleet", alternate_during_mutable_parse)
    monkeypatch.setattr(config_staging, "validate", observe_validation)
    plan = config_staging.render_git_configuration([staging_case.paths], revision=staging_case.package.source_revision)
    digest = plan.effects["fleet_sources"]["primary"]["fleet"]["sha256"]
    assert plan.blob(digest) == original.encode()
    assert validated_managers == ["primary-manager"]
    worker_conf = plan.content(_changes(plan)[staging_case.paths.bot_runtime("primary-worker") / "bot.conf"])
    assert b"export MANAGER_TMUX=primary-manager\n" in worker_conf


@pytest.mark.parametrize("projects", [None, b"projects: {}\n"])
def test_staged_guards_and_provenance_use_captured_declarations(staging_case, monkeypatch, projects):
    """A concurrent save can be undone before the final freshness check."""
    case = staging_case
    manifest, registry = case.paths.fleet_yaml, case.paths.projects_yaml
    original = manifest.read_bytes()
    if projects is not None:
        registry.write_bytes(projects)
    validate = config_staging.validate
    reopened = []
    real_open = io.open

    def observe_open(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file) in (manifest, registry) and "r" in mode:
            reopened.append(file)
        return real_open(file, mode, *args, **kwargs)

    def edit_after_validation(*args, **kwargs):
        result = validate(*args, **kwargs)
        manifest.write_bytes(original.replace(b"primary-worker", b"other-worker")
                             .replace(b"primary-human", b"other-human"))
        if projects is None:
            registry.write_bytes(b"projects: {}\n")
        else:
            registry.unlink()
        # Both Path.open and the provenance hasher's built-in open.
        patch.setattr(io, "open", observe_open)
        patch.setattr("builtins.open", observe_open)
        return result

    builder = ConfigPlanBuilder(case.root, effects={})
    with monkeypatch.context() as patch:
        patch.setattr(config_staging, "validate", edit_after_validation)
        config_staging._render_configuration(
            [case.paths], builder, root=case.root, package=case.package,
            log=lambda message: None, validation_warning=None, declaration_edit=None)
    with pytest.raises(ConfigInputChanged, match="input changed"):
        builder.freeze(case.package.source_revision)
    assert not (case.root / "state/update-work/render").exists()
    manifest.write_bytes(original)
    if projects is None:
        registry.unlink()
    else:
        registry.write_bytes(projects)
    plan = builder.freeze(case.package.source_revision)
    changes = _changes(plan)
    host = case.root / "runtime/_host"
    assert plan.content(changes[host / "bot-handles"]) == b"primary-manager\nprimary-worker\n"
    assert plan.content(changes[host / "mention-allowlist"]) == b"primary-human\n"
    files = json.loads(plan.content(changes[case.paths.runtime / "composed.json"]))["files"]
    for path, content in ((manifest, original), (registry, projects)):
        assert files[path.name] == {"path": str(path), "present": content is not None,
                                    "sha256": hashlib.sha256(content).hexdigest() if content is not None else None}
    assert reopened == []
    plan.check_fresh()


def test_template_cannot_change_an_aliased_host_allowlist(staging_case):
    case = staging_case
    manifest = case.paths.fleet_yaml
    captured = (manifest.read_text().replace("mention_allowlist: [primary-human]",
                                             "mention_allowlist: &shared [stage-skill]")
                .replace("channels: []", "channels: []\n    skills: *shared"))
    manifest.write_text(captured)
    _write(case.paths.overlay_templates / "claude.md.j2",
           "{% set _ = fleet.defaults.skills.append('temporary') %}{{ fleet.defaults.skills | join(',') }}")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    changes = _changes(plan)
    assert b"temporary" in plan.content(changes[case.paths.bot_runtime("primary-worker") / "CLAUDE.md"])
    assert plan.content(changes[case.root / "runtime/_host/mention-allowlist"]) == b"stage-skill\n"
    assert manifest.read_text() == captured
    plan.check_fresh()


def test_host_guards_include_the_reviewed_replacement(staging_case):
    case = staging_case
    _publish_mission_snapshot(case)
    shutil.rmtree(case.root / "state/update-work/render")
    manifest = case.paths.fleet_yaml
    original = manifest.read_bytes()
    replacement = original.replace(b"primary-worker", b"reviewed-worker").replace(
        b"primary-human", b"reviewed-human")
    plan = config_staging.render_git_configuration(
        [case.paths], revision=case.package.source_revision,
        declaration_edit=(manifest, original, replacement))
    changes = _changes(plan)
    host = case.root / "runtime/_host"
    assert plan.content(changes[host / "bot-handles"]) == b"primary-manager\nreviewed-worker\n"
    assert plan.content(changes[host / "mention-allowlist"]) == b"reviewed-human\n"
    assert manifest.read_bytes() == original
    plan.check_fresh()


@pytest.mark.parametrize("line", ["agent_cli: codex", "runtime: codex"])
def test_stage_refuses_a_bot_declared_to_run_a_cli_with_no_adapter(staging_case, line):
    """#2145: `config plan` stages only what `validate` passes. `agent_cli: codex`
    waits for the execution adapter (#2149); the leftover draft key `runtime:`
    with a non-claude value is refused rather than staged as a claude bot."""
    manifest = staging_case.paths.fleet_yaml
    anchor = "      expertise: [stage-role]\n      skills: [stage-skill]\n"
    assert manifest.read_text().count(anchor) == 1, "the fixture's worker stanza moved"
    manifest.write_text(manifest.read_text().replace(anchor, anchor + f"      {line}\n"))
    with pytest.raises(PlanError, match="invalid fleet configuration: bot 'primary-worker'"):
        config_staging.render_git_configuration([staging_case.paths], revision=staging_case.package.source_revision)


def test_stage_freezes_prefixed_host_ingest_identity(staging_case, tmp_path, monkeypatch):
    override = _write(tmp_path / "host-system.yaml",
                      "host: { unit_prefix: claudlobby-canary, jobs: { plane-daemon: { enroll: true } } }\n")
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(override))
    plan = config_staging.render_git_configuration([staging_case.paths], revision=staging_case.package.source_revision)
    host_linux = [(declaration, item) for declaration, item in _units(staging_case, plan, "Linux")
                  if declaration.scope == "host"]
    ingest = [(declaration, item) for declaration, item in host_linux if item["phase"] == "ingest"]
    assert len(ingest) == 1
    assert ingest[0][0].source.name == "claudlobby-canary-plane-daemon.service"
    assert not any(declaration.source.name == "claudlobby-plane-daemon.service"
                   for declaration, _ in host_linux)
    override.write_text("host: { unit_prefix: claudlobby-changed }\n")
    with pytest.raises(PlanError, match="input changed"):
        plan.check_fresh()


def test_staged_fleet_job_declared_dormant_is_not_enrollment_authority(staging_case):
    manifest = staging_case.paths.fleet_yaml
    source = manifest.read_text()
    source = source.replace("observability: false", "observability: false\n    timers: true")
    source = source.replace("channels: []", "channels: []\n    jobs:\n      weekly-worker-restart: {enroll: false}")
    manifest.write_text(source)
    plan = config_staging.render_git_configuration([staging_case.paths], revision=staging_case.package.source_revision)
    for platform in ("Linux", "Darwin"):
        jobs = [item for _declaration, item in _units(staging_case, plan, platform)
                if "weekly-worker-restart" in item["source"]]
        assert jobs and all(item["enroll"] is False for item in jobs)


_SAME_POLICY = dict.fromkeys(("instructions", "settings", "tools", "skills"), "same")
_UNKNOWN_POLICY = dict.fromkeys(_SAME_POLICY, "unknown")


@pytest.mark.parametrize("edit,expected", [
    ("none", _SAME_POLICY),
    ("body", dict(_SAME_POLICY, instructions="changed")),
    ("permissions", dict(_SAME_POLICY, settings="changed")),
    ("default", dict(_SAME_POLICY, settings="changed")),
    ("owner", _UNKNOWN_POLICY),
    ("tool", dict(_SAME_POLICY, tools="changed")),
    ("script", dict(_SAME_POLICY, skills="changed")),
    ("mode", dict(_SAME_POLICY, skills="changed")),
    ("removed", dict(_SAME_POLICY, skills="changed")),
    ("added", dict(_SAME_POLICY, skills="changed")),
])
def test_staged_policy_compares_actual_rendered_files(staging_case, monkeypatch, edit, expected):
    case = staging_case
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text()
                        .replace("primary-manager:\n", "primary-manager:\n      guardrails: [stage-limit]\n")
                        .replace("primary-worker:\n", "primary-worker:\n      auto_compact_window: 700000\n"))
    rule = _write(case.root / "library/guardrails/stage-limit.md",
                  "---\ntitle: Stage limit\ndescription: Limit edits.\npermissions:\n  deny: [Edit]\n"
                  "---\n# Stage limit\nReview changes.\n")
    installation = case.package.installation
    first = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(first, installation, first.revision)
    shutil.rmtree(first.directory)

    script = case.root / "library/skills/stage-skill/scripts/run.sh"
    template = case.root / "library/tools/stage-tool/stage-tool.sh.j2"
    if edit == "body":
        rule.write_text(rule.read_text().replace("Review changes.", "Review every change."))
    elif edit == "permissions":
        rule.write_text(rule.read_text().replace("[Edit]", "[NotebookEdit]"))
    elif edit == "default":
        monkeypatch.setattr(config, "DEFAULT_AUTO_COMPACT_WINDOW", 600000)
    elif edit == "owner":
        manifest.write_text(manifest.read_text().replace("name: primary", "name: secondary"))
    elif edit == "tool":
        template.write_text("#!/bin/sh\necho changed\n")
    elif edit == "script":
        script.write_text("#!/bin/sh\necho changed\n")
    elif edit == "mode":
        script.chmod(0o644)
    elif edit == "removed":
        script.unlink()
    elif edit == "added":
        script.with_name("copy.sh").write_bytes(script.read_bytes())
    paths = replace(case.paths, package=replace(case.package, source_revision="b" * 40))
    plan = config_staging.render_git_configuration([paths], revision=paths.package.source_revision)
    worker = paths.bot_runtime("primary-worker") / ".claude/settings.local.json"
    if edit != "owner":
        assert current["fleets"]["primary"]["fleet"] == manifest.read_text()
        assert _changes(plan)[worker].after == _changes(first)[worker].after
    if edit == "default":
        manager = paths.bot_runtime("primary-manager") / ".claude/settings.local.json"
        assert json.loads(plan.content(_changes(plan)[manager]))["autoCompactWindow"] == 600000
        assert json.loads(plan.content(_changes(plan)[worker]))["autoCompactWindow"] == 700000

    # The frozen generations remain comparable after the authoring overlay disappears.
    rule.unlink()
    script.unlink(missing_ok=True)
    template.unlink()
    result = _compare_staged_policy(current, plan, installation=installation,
                                    current_fingerprint=current["fingerprint"], render_fingerprint=plan.fingerprint)
    assert result == expected


def test_staged_policy_requires_complete_pinned_files(staging_case):
    case = staging_case
    installation = case.package.installation
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(plan, installation, plan.revision)
    unknown = _UNKNOWN_POLICY

    def compare(snapshot, current_pin=current["fingerprint"], render_pin=plan.fingerprint):
        return _compare_staged_policy(snapshot, plan, installation=installation,
                                      current_fingerprint=current_pin, render_fingerprint=render_pin)

    assert compare(current, current_pin="0" * 64) == compare(current, render_pin="0" * 64) == unknown
    target = case.paths.bot_runtime("primary-worker") / "CLAUDE.md"
    outputs = current["owned_outputs"]
    row = next(item for item in outputs if item["target"] == str(target))
    rest = [item for item in outputs if item != row]
    for rows in (rest, rest + [dict(row, state={"kind": "absent"})],
                 outputs + [dict(row, target=f"{target.parent}/./CLAUDE.md")]):
        bad = dict(current, owned_outputs=rows)
        bad["fingerprint"] = _fingerprint(bad)
        assert compare(bad, bad["fingerprint"]) == unknown
    row["state"]["mode"] ^= 0o100
    assert compare(current) == unknown
    current["fingerprint"] = _fingerprint(current)
    assert compare(current, current["fingerprint"]) == dict(_SAME_POLICY, instructions="changed")
    blob = plan.directory / "files" / row["state"]["sha256"]
    blob.write_bytes(b"private-sentinel")
    assert compare(current, current["fingerprint"]) == unknown
    blob.unlink()
    assert compare(current, current["fingerprint"]) == unknown


def test_staged_policy_requires_unambiguous_verified_trees(staging_case):
    case = staging_case
    installation = case.package.installation
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(plan, installation, plan.revision)
    target = _skills_copy(case, plan).target
    rest = [row for row in current["owned_outputs"] if row["target"] != target]
    tree = _skills_copy(case, plan).after
    entry = tree["files"]["stage-skill/scripts/run.sh"]

    def compare(*rows):
        snapshot = dict(current, owned_outputs=rest + list(rows))
        snapshot["fingerprint"] = _fingerprint(snapshot)
        return _compare_staged_policy(snapshot, plan, installation=installation,
                                      current_fingerprint=snapshot["fingerprint"], render_fingerprint=plan.fingerprint)

    row = {"target": target, "state": tree}
    assert compare() == _UNKNOWN_POLICY
    assert compare(dict(row, state={"kind": "absent"})) == _UNKNOWN_POLICY
    assert compare(row, {"target": target + "/extra", "state": {"kind": "file", **entry}}) == _UNKNOWN_POLICY
    for invalid in ("stage-skill", "invalid\0name"):
        conflict = dict(tree, files={**tree["files"], invalid: entry})
        assert compare(dict(row, state=conflict)) == _UNKNOWN_POLICY
    assert compare(dict(row, state=dict(tree, files={}))) == dict(_SAME_POLICY, skills="changed")

    # Even with a known mode difference, missing or corrupt candidate bytes take precedence.
    changed = dict(row, state=dict(tree, mode=0o700))
    assert compare(changed) == dict(_SAME_POLICY, skills="changed")
    blob = plan.directory / "files" / entry["sha256"]
    saved = blob.rename(blob.with_suffix(".copy"))
    blob.symlink_to(saved)
    assert compare(changed) == _UNKNOWN_POLICY
    blob.unlink()
    blob.write_bytes(b"corrupt")
    assert compare(changed) == _UNKNOWN_POLICY
    blob.unlink()
    assert compare(changed) == _UNKNOWN_POLICY


@pytest.fixture
def unit_publication(staging_case):
    """Retain the published snapshot and remove the fixture's old render. No live files exist."""
    case = staging_case
    first = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(first, case.package.installation, first.revision)
    timers = _files(first, _changes(first)[case.paths.runtime_fleet / "timers"])
    shutil.rmtree(first.directory)
    paths = replace(case.paths, package=replace(case.package, source_revision="b" * 40))
    return paths, current, timers


@pytest.mark.parametrize("edit", ["enroll", "remove"])
def test_staged_unit_comparison_includes_dormant_jobs_and_membership(unit_publication, monkeypatch, edit):
    paths, current, _ = unit_publication
    defaults = deepcopy(config._load_system_defaults())
    jobs = defaults["defaults"]["jobs"]
    if edit == "enroll":
        jobs["weekly-worker-restart"]["enroll"] = True
    else:
        del jobs["weekly-worker-restart"]
    monkeypatch.setattr(config, "_load_system_defaults", lambda: defaults)
    plan = config_staging.render_git_configuration([paths], revision=paths.package.source_revision)
    candidate = snapshot_from_plan(plan, paths.package.installation, plan.revision)
    assert current["fleets"] == candidate["fleets"]
    for platform in ("Linux", "Darwin"):
        before = [item for item in current["units"] if item["platform"] == platform]
        after = [item for item in candidate["units"] if item["platform"] == platform]
        dormant = [item for item in before if "weekly-worker-restart" in item["source"]]
        assert dormant and all(item["enroll"] is False for item in dormant)
        # In the enrollment case even the native file digests are unchanged.
        assert after == [dict(item, enroll=True) if item in dormant else item
                         for item in before if edit == "enroll" or item not in dormant]
        assert _compare_staged_git_units(current, plan, platform, installation=paths.package.installation,
                                         current_fingerprint=current["fingerprint"],
                                         render_fingerprint=plan.fingerprint) == "changed"


@pytest.mark.parametrize("platform", ["Linux", "Darwin"])
def test_staged_unit_comparison_requires_both_members_of_a_job_family(staging_case, platform):
    case = staging_case
    installation = case.package.installation
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(plan, installation, plan.revision)

    def compare(snapshot, staged):
        return _compare_staged_git_units(snapshot, staged, platform, installation=installation,
                                         current_fingerprint=snapshot["fingerprint"],
                                         render_fingerprint=staged.fingerprint)

    assert any(row["scope"] == "host" and row["admission"] and row["admission"]["mode"] == "exec"
               for row in current["units"])
    assert compare(current, plan) == "same"
    partial = deepcopy(plan)
    members = {Path(row["source"]).suffix: row for row in partial.effects["units"] if row["platform"] == platform
               and Path(row["source"]).stem == "com.primary.weekly-worker-restart"}
    for row in members.values():
        assert row["enroll"] is False
        row["enroll"] = True
    assert compare(current, partial) == "unknown"
    for row in members.values():
        row["enroll"] = False

    # On Linux drop only the timer first, then also its service.
    files = _changes(partial)[case.paths.runtime_fleet / "timers"].after["files"]
    for suffix in ((".timer", ".service") if platform == "Linux" else (".plist",)):
        row = members[suffix]
        partial.effects["units"].remove(row)
        del files[Path(row["source"]).name]
        incomplete = snapshot_from_plan(partial, installation, partial.revision)
        assert compare(current, partial) == "unknown"
        assert compare(incomplete, plan) == "unknown"
        assert compare(incomplete, partial) == "unknown"


def test_staged_unit_comparison_uses_the_placed_schedule_for_one_platform(unit_publication, monkeypatch):
    paths, current, before = unit_publication
    original = composer._calendar_seconds

    def moved(schedules, slot):
        seconds = original(schedules, slot)
        if "keepalive" in seconds:
            seconds["keepalive"] = (seconds["keepalive"] + 1) % 60
        return seconds

    monkeypatch.setattr(composer, "_calendar_seconds", moved)
    plan = config_staging.render_git_configuration([paths], revision=paths.package.source_revision)
    after = _files(plan, _changes(plan)[paths.runtime_fleet / "timers"])
    timer = "com.primary.keepalive.timer"
    assert before["com.primary.keepalive.plist"] == after["com.primary.keepalive.plist"]
    assert [line for line in before[timer].splitlines() if line.startswith(b"OnCalendar=")] != [
        line for line in after[timer].splitlines() if line.startswith(b"OnCalendar=")]
    for platform, expected in (("Linux", "changed"), ("Darwin", "same")):
        assert _compare_staged_git_units(current, plan, platform, installation=paths.package.installation,
                                         current_fingerprint=current["fingerprint"],
                                         render_fingerprint=plan.fingerprint) == expected


def test_staged_unit_comparison_requires_complete_pinned_evidence(staging_case):
    case = staging_case
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    current = snapshot_from_plan(plan, case.package.installation, plan.revision)

    def compare(snapshot, platform="Darwin", *, render_pin=plan.fingerprint):
        return _compare_staged_git_units(snapshot, plan, platform, installation=case.package.installation,
                                         current_fingerprint=snapshot["fingerprint"], render_fingerprint=render_pin)

    current["units"].reverse()
    assert compare(current) == "unknown"  # stale publication fingerprint
    current["fingerprint"] = _fingerprint(current)
    assert compare(current) == "same"
    assert compare(current, "unsupported") == compare(current, render_pin="0" * 64) == "unknown"
    rows = current["units"]
    unit = next(item for item in rows if item["platform"] == "Darwin")
    for patch in ({"units": []}, {"units": rows + [unit]}, {"units": [item for item in rows if item != unit]},
                  {"installation": "/other"}, {"units": [dict(unit, enroll="private-sentinel")]}):
        bad = {**current, **patch}
        bad["fingerprint"] = _fingerprint(bad)
        assert compare(bad) == "unknown"
    (plan.directory / "files" / unit["sha256"]).write_bytes(b"private-sentinel")
    assert compare(current) == "unknown"


@pytest.mark.parametrize("platform", ["Linux", "Darwin"])
def test_staged_unit_comparison_requires_owned_empty_host_tree(staging_case, platform):
    case = staging_case
    case.paths.fleet_yaml.unlink()
    installation = case.package.installation
    timers = case.root / "runtime/_host/timers"
    jobs = {name: {"enroll": False} for name in config.load_host_jobs()}

    def render(revision):
        _write(config.host_override_path(), json.dumps({"host": {"jobs": jobs}}))
        package = replace(case.package, source_revision=revision)
        return config_staging.render_git_configuration([], revision=revision, root=case.root, package=package)

    def compare(snapshot, plan):
        return _compare_staged_git_units(snapshot, plan, platform, installation=installation,
                                         current_fingerprint=snapshot["fingerprint"],
                                         render_fingerprint=plan.fingerprint)

    first = render("a" * 40)
    current = snapshot_from_plan(first, installation, first.revision)
    assert current["fleets"] == {} and current["units"] == []
    assert _files(first, _changes(first)[timers]) == {}
    shutil.rmtree(first.directory)
    empty = render("b" * 40)
    assert compare(current, empty) == "same"
    missing = replace(empty, changes=tuple(c for c in empty.changes if c.target != str(timers)))
    assert compare(current, missing) == "unknown"
    assert compare(snapshot_from_plan(missing, installation, missing.revision), empty) == "unknown"

    shutil.rmtree(empty.directory)
    jobs["plane-host-probe"]["enroll"] = True
    added = render("c" * 40)
    assert compare(current, added) == "changed"
    enrolled = snapshot_from_plan(added, installation, added.revision)
    assert compare(enrolled, added) == "same"

    def assert_conflict(plan):
        conflict = snapshot_from_plan(plan, installation, plan.revision)
        assert compare(conflict, added) == "unknown"
        assert compare(enrolled, plan) == "unknown"
        assert compare(conflict, plan) == "unknown"

    # A host never writes fleet manifests, even for a disabled job.
    stem = Path(enrolled["units"][0]["source"]).stem
    for name in ("DORMANT", "BRIEFING_EXPECTED"):
        stale = deepcopy(added)
        content = composer._timers_manifest_text(name, {stem}).encode()
        digest = hashlib.sha256(content).hexdigest()
        (stale.directory / "files" / digest).write_bytes(content)
        _changes(stale)[timers].after["files"][name] = {"mode": 0o644, "sha256": digest}
        assert_conflict(stale)
    dormant = deepcopy(added)
    for unit in dormant.effects["units"]:
        unit["enroll"] = False
    assert_conflict(dormant)

    # Dropping one platform's declarations and files cannot prove an empty host.
    partial = snapshot_from_plan(added, installation, added.revision)
    files = next(o["state"]["files"] for o in partial["owned_outputs"] if o["target"] == str(timers))
    for unit in partial["units"]:
        if unit["platform"] == platform:
            del files[Path(unit["source"]).name]
    partial["units"] = [unit for unit in partial["units"] if unit["platform"] != platform]
    partial["fingerprint"] = _fingerprint(partial)
    assert compare(partial, added) == "unknown"


@pytest.mark.parametrize("platform", ["Linux", "Darwin"])
def test_staged_unit_comparison_requires_every_timer_tree_with_other_units_present(staging_case, tmp_path, platform):
    case = staging_case
    installation = case.package.installation
    # The primary fleet writes both manifests with headers only.
    enrolled = {name: {"enroll": True} for name in config._load_system_defaults()["defaults"]["jobs"]}
    case.paths.fleet_yaml.write_text(case.paths.fleet_yaml.read_text().replace(
        "channels: []", f"channels: []\n    jobs: {json.dumps(enrolled)}"))
    external = _fleet(case.root, tmp_path / "vault/fleets/other", "other", case.package)
    original = external.fleet_yaml.read_text()
    authored = original.replace("channels: []", """channels: []
    jobs:
      keepalive: {enroll: false}
      extra: {enroll: false, script: "$CLAUDLOBBY_NATIVE_DIR/keepalive-all.sh"}""")
    external.fleet_yaml.write_text(
        authored + '      briefing: {slots: {morning: "*-*-* 08:30:00", evening: "*-*-* 17:30:00"}}\n'
        '  sweep: {enabled: true, owner_bot: other-worker, repos: [example/project]}\n')
    jobs = {name: {"enroll": False} for name in config.load_host_jobs()}
    _write(config.host_override_path(), json.dumps({"host": {"jobs": jobs}}))
    plan = config_staging.render_git_configuration([case.paths, external], revision=case.package.source_revision)
    current = snapshot_from_plan(plan, installation, plan.revision)
    host = case.root / "runtime/_host/timers"
    assert _files(plan, _changes(plan)[host]) == {}

    def compare(snapshot, staged):
        return _compare_staged_git_units(snapshot, staged, platform, installation=installation,
                                         current_fingerprint=snapshot["fingerprint"],
                                         render_fingerprint=staged.fingerprint)

    def assert_incomplete(missing):
        incomplete = snapshot_from_plan(missing, installation, missing.revision)
        assert compare(current, missing) == "unknown"
        assert compare(incomplete, plan) == "unknown"
        assert compare(incomplete, missing) == "unknown"

    assert compare(current, plan) == "same"
    bot_file = next(Path(row["source"]) for row in current["units"]
                    if row["platform"] == platform and row["bot"] == "other-worker")
    template = external.runtime_fleet / "timers" / composer.job_failed_template("com.other")
    for target in (bot_file, template):
        dormant = deepcopy(plan)
        for row in dormant.effects["units"]:
            if Path(row["source"]).with_suffix("") == target.with_suffix(""):
                row["enroll"] = False
        assert_incomplete(dormant)

    for target in (host, case.paths.runtime_fleet / "timers", template.parent, bot_file, template):
        # Remove one tree or file and its matching declarations.
        units = [row for row in plan.effects["units"] if not Path(row["source"]).is_relative_to(target)]
        missing = replace(plan, effects={**plan.effects, "units": units},
                          changes=tuple(c for c in plan.changes if c.target != str(target)))
        if target == template:
            missing = deepcopy(missing)
            del _changes(missing)[template.parent].after["files"][template.name]
        assert_incomplete(missing)

    # Leave the declarations intact and omit one complete family at a time.
    morning = "com.other.briefing-other-worker-morning"
    for stem in (morning, "com.other.code-audit-sweep", "com.other.keepalive", "com.other.extra",
                 "com.other.weekly-worker-restart"):
        missing = deepcopy(plan)
        files = _changes(missing)[template.parent].after["files"]
        assert morning.encode() in missing.blob(files["BRIEFING_EXPECTED"]["sha256"])
        assert all(key in missing.blob(files["DORMANT"]["sha256"])
                   for key in (b"com.other.keepalive", b"com.other.weekly-worker-restart"))
        for suffix in (".service", ".timer", ".plist"):
            del files[stem + suffix]
        missing.effects["units"] = [row for row in plan.effects["units"] if Path(row["source"]).stem != stem]
        assert_incomplete(missing)

    primary = case.paths.runtime_fleet / "timers"
    assert all(row["enroll"] for row in current["units"] if row["fleet"] == "primary")
    # Both enrollment directions can contradict the frozen override even
    # when every row agrees with its siblings and the updated manifest.
    for directory, stem in ((primary, "com.primary.keepalive"), (template.parent, "com.other.keepalive")):
        wrong = deepcopy(plan)
        for row in wrong.effects["units"]:
            if Path(row["source"]).stem == stem:
                row["enroll"] = not row["enroll"]
        dormant = {Path(row["source"]).stem for row in wrong.effects["units"]
                   if Path(row["source"]).parent == directory and not row["enroll"]}
        content = composer._timers_manifest_text("DORMANT", dormant).encode()
        digest = hashlib.sha256(content).hexdigest()
        (wrong.directory / "files" / digest).write_bytes(content)
        _changes(wrong)[directory].after["files"]["DORMANT"]["sha256"] = digest
        assert_incomplete(wrong)

    for name in ("DORMANT", "BRIEFING_EXPECTED"):
        for directory in (primary, template.parent):
            missing = deepcopy(plan)
            del _changes(missing)[directory].after["files"][name]
            assert_incomplete(missing)
        # A real, intact blob with the wrong membership is still incomplete.
        wrong = deepcopy(plan)
        _changes(wrong)[template.parent].after["files"][name] = _changes(plan)[primary].after["files"][name]
        assert_incomplete(wrong)
        blob = plan.directory / "files" / _changes(plan)[template.parent].after["files"][name]["sha256"]
        original_bytes = blob.read_bytes()
        blob.write_bytes(b"truncated")
        assert compare(current, plan) == "unknown"
        blob.write_bytes(original_bytes)

    # Real job removal and roster changes have complete evidence on both sides.
    shutil.rmtree(plan.directory)
    external.fleet_yaml.write_text(original)
    removed = config_staging.render_git_configuration([case.paths, external], revision=case.package.source_revision)
    assert "com.other.extra.timer" not in _changes(removed)[template.parent].after["files"]
    assert compare(current, removed) == "changed"
    after_removal = snapshot_from_plan(removed, installation, removed.revision)
    shutil.rmtree(removed.directory)
    external.fleet_yaml.write_text(original + "    extra-worker: {expertise: [stage-role]}\n")
    added = config_staging.render_git_configuration([case.paths, external], revision=case.package.source_revision)
    assert compare(after_removal, added) == "changed"


@pytest.mark.parametrize("timers, inherited", [(False, False), (True, False), (True, True)])
def test_staged_unit_comparison_sweep_can_share_a_default_basename(staging_case, monkeypatch, timers, inherited):
    case = staging_case
    defaults = deepcopy(config._load_system_defaults())
    jobs = {"code-audit-sweep": {"script": "$CLAUDLOBBY_NATIVE_DIR/code-audit-sweep.sh"}}
    if inherited:
        jobs["code-audit-sweep"]["enroll"] = True
    defaults["defaults"]["jobs"] = jobs if inherited else {}
    monkeypatch.setattr(config, "_load_system_defaults", lambda: defaults)
    manifest = case.paths.fleet_yaml
    source = manifest.read_text().replace("system_defaults:\n", f"system_defaults:\n    timers: {timers}\n")
    if not inherited:
        source = source.replace("channels: []", f"channels: []\n    jobs: {json.dumps(jobs)}")
    manifest.write_text(source + "  sweep: {enabled: true, owner_bot: primary-worker, repos: [example/project]}\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    directory = case.paths.runtime_fleet / "timers"
    files = _changes(plan)[directory].after["files"]
    assert {name for name in files if name.endswith(".timer")} == {"com.primary.code-audit-sweep.timer"}
    assert ("DORMANT" in files) == timers
    wrong = deepcopy(plan)
    if timers:
        del _changes(wrong)[directory].after["files"]["DORMANT"]
    else:
        for row in wrong.effects["units"]:
            if Path(row["source"]).stem == "com.primary.code-audit-sweep":
                row["enroll"] = False
    _assert_unit_conflict(case, plan, wrong)


def _assert_unit_conflict(case, plan, wrong):
    current = snapshot_from_plan(plan, case.package.installation, plan.revision)
    conflict = snapshot_from_plan(wrong, case.package.installation, wrong.revision)

    def compare(snapshot, staged, platform):
        return _compare_staged_git_units(snapshot, staged, platform, installation=case.package.installation,
                                         current_fingerprint=snapshot["fingerprint"],
                                         render_fingerprint=staged.fingerprint)

    for platform in ("Linux", "Darwin"):
        assert compare(current, plan, platform) == "same"
        assert compare(current, wrong, platform) == "unknown"
        assert compare(conflict, plan, platform) == "unknown"
        assert compare(conflict, wrong, platform) == "unknown"


@pytest.mark.parametrize("disabled", [None, "enabled", "timers"])
def test_staged_unit_comparison_respects_explicit_job_eligibility(staging_case, disabled):
    case = staging_case
    manifest = case.paths.fleet_yaml
    # A singleton never gets manager-checkin, even if explicitly armed.
    source = manifest.read_text().split("    primary-worker:\n")[0]
    if disabled:
        source = source.replace("system_defaults:\n", f"system_defaults:\n    {disabled}: false\n")
    manifest.write_text(source.replace(
        "channels: []", "channels: []\n    jobs: {manager-checkin: {enroll: true}, keepalive: {enroll: false}}"))
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    directory = case.paths.runtime_fleet / "timers"
    files = _changes(plan)[directory].after["files"]
    assert "com.primary.manager-checkin.timer" not in files
    assert ("com.primary.keepalive.timer" in files) == (disabled is None)

    # Move a real resident pair under fleet ownership, preserving its bytes and bindings.
    wrong = deepcopy(plan)
    changes = _changes(wrong)
    fleet_files = changes[directory].after["files"]
    resident = config.host_unit_name("plane-view")
    for row in wrong.effects["units"]:
        source = Path(row["source"])
        if source.stem == resident:
            fleet_files[source.name] = changes[source.parent].after["files"].pop(source.name)
            row.update(source=str(directory / source.name), scope="fleet", fleet="primary")
    assert {resident + ".service", resident + ".plist"} <= fleet_files.keys()
    _assert_unit_conflict(case, plan, wrong)


def test_staged_unit_comparison_rejects_dormant_manager_checkin_for_singleton(staging_case, monkeypatch):
    case = staging_case
    installation = case.package.installation
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text().split("    primary-worker:\n")[0])
    # Simulate a producer that kept the complete dormant family after losing its worker.
    with monkeypatch.context() as patch:
        patch.setattr(composer, "LEAF_MANAGER_GATED_JOBS", frozenset())
        stale = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    files = _files(stale, _changes(stale)[case.paths.runtime_fleet / "timers"])
    assert b"com.primary.manager-checkin" in files["DORMANT"]
    retained = snapshot_from_plan(stale, installation, stale.revision)

    def assert_conflict(plan):
        for platform in ("Linux", "Darwin"):
            assert _compare_staged_git_units(retained, plan, platform, installation=installation,
                                             current_fingerprint=retained["fingerprint"],
                                             render_fingerprint=plan.fingerprint) == "unknown"

    assert_conflict(stale)
    shutil.rmtree(stale.directory)
    assert_conflict(config_staging.render_git_configuration([case.paths], revision=case.package.source_revision))


def test_stage_renders_bots_timers_and_host_guards_without_live_writes(staging_case):
    case = staging_case
    worker = case.paths.bot_runtime("primary-worker")
    _write(worker / ".claude/settings.local.json", '{"permissions":{"allow":["old"]}}')
    _write(worker / "tools/stale.sh", "old tool\n")
    _write(worker / "memory/keep.md", "durable context\n")
    _write(worker / "data/keep.json", '{"durable":true}')
    _write(worker / "projects/wip.txt", "operator work\n")
    _write(case.root / "state/plane/plane.db", "existing registry state\n")
    _write(case.paths.runtime_fleet / "timers/old.service", "old fleet unit\n")
    _write(case.root / "runtime/_host/timers/old.service", "old host unit\n")
    _write(Path.home() / "Library/LaunchAgents/existing.plist", "existing enrollment\n")
    _write(Path.home() / ".config/systemd/user/existing.service", "existing enrollment\n")
    access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
    existing_access = {"dmPolicy": "open", "allowFrom": ["runtime-user"],
                       "groups": {"-10042": {"requireMention": False}},
                       "pending": {"request": {"user": "runtime-user"}}}
    _write(access, json.dumps(existing_access))
    store = case.root / "state/update-work/render"
    before = (_tree(case.root, excluding=store), _tree(Path.home()))

    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)

    assert (_tree(case.root, excluding=store), _tree(Path.home())) == before
    assert plan.directory == store
    assert read_rendered(case.root, plan.fingerprint) == plan
    plan.check_fresh()
    changes = _changes(plan)
    assert plan.effects["restart_bots"] == ["primary/primary-manager", "primary/primary-worker"]
    assert plan.effects["restart_reason"] == (
        "an update that has something to apply stops every running bot and starts it again; "
        "a stopped bot stays stopped")
    assert plan.effects["reload_supervision"] is True
    # The proposal's enrollment list covers both native representations, not
    # whichever files happen to remain installed on the development host.
    linux = _units(case, plan, "Linux")
    darwin = _units(case, plan, "Darwin")
    assert len([item for _, item in linux if item["scope"] == "bot"]) == 2
    assert len([item for _, item in darwin if item["scope"] == "bot"]) == 2
    assert all(item["phase"] == "bots" for _, item in linux if item["scope"] == "bot")
    assert any(item["phase"] == "ingest" for _, item in linux)
    assert all(item["phase"] == "producers" for _, item in linux
               if item["scope"] == "fleet")
    with pytest.raises(PlanError, match="service files are not as they were published"):
        current_git_declarations(snapshot_from_plan(plan, case.package.installation, plan.revision), "Linux")
    for bot in ("primary-manager", "primary-worker"):
        directory = case.paths.bot_runtime(bot)
        conf = plan.content(changes[directory / "bot.conf"]).decode()
        assert str(case.cli) in conf and str(case.package.runtime_native) in conf
        assert f"CLAUDLOBBY_INSTALLATION={case.package.installation.directory}" in conf
        assert "CLAUDLOBBY_RELEASE_ID" not in conf
        assert str(case.root) in conf and f"runtime/bots/{bot}" in conf
        assert "claudlobby-render-" not in conf
        assert plan.content(changes[directory / "CLAUDE.md"])
        assert str(directory).encode() in plan.content(changes[directory / f"com.primary.{bot}.service"])
        assert plan.content(changes[directory / f"com.primary.{bot}.plist"])
        assert changes[directory / ".cli/bin/claudlobby"].after == {
            "kind": "symlink", "target": str(case.cli)}
    settings = json.loads(plan.content(changes[worker / ".claude/settings.local.json"]))
    assert "Write" in settings["permissions"]["deny"]
    assert "Bash(echo *)" in settings["permissions"]["allow"]
    assert "Skill(stage-skill)" in settings["permissions"]["allow"]
    tools = changes[worker / "tools"]
    staged_tools = _files(plan, tools)  # the declared tool, and the composer's gh wrapper and signature
    assert set(staged_tools) == {"stage-tool.sh", "gh", "github-signature.json"}
    assert staged_tools["stage-tool.sh"] == f"#!/bin/sh\necho '{worker}/data'\n".encode()
    assert tools.after["files"]["stage-tool.sh"]["mode"] == 0o755
    skills = _files(plan, changes[worker / ".claude/skills"])
    assert skills["stage-skill/SKILL.md"] == (case.root / "library/skills/stage-skill/SKILL.md").read_bytes()
    for destination in (case.paths.runtime_fleet / "timers", case.root / "runtime/_host/timers"):
        timers = _files(plan, changes[destination])
        assert any(name.endswith(".timer") for name in timers)
        assert any(name.endswith(".plist") for name in timers)
        assert "old.service" not in timers
        assert all(b"claudlobby-render-" not in content for content in timers.values())
    host = case.root / "runtime/_host"
    assert plan.content(changes[host / "bot-handles"]) == b"primary-manager\nprimary-worker\n"
    assert plan.content(changes[host / "mention-allowlist"]) == b"primary-human\n"
    staged_access = json.loads(plan.content(changes[access]))
    assert staged_access["pending"] == existing_access["pending"]
    assert staged_access["groups"]["-10042"]["requireMention"] is True
    assert changes[access].after["mode"] == 0o600
    assert not any(target.is_relative_to(case.root / "state/plane") for target in changes)
    assert all(changes.get(worker / directory) is None for directory in ("memory", "data", "projects"))


def test_stage_refuses_incomplete_timer_compose_before_replacing_live_tree(
        staging_case, monkeypatch):
    case = staging_case
    live = case.paths.runtime_fleet / "timers"
    _write(live / "com.primary.keepalive.timer", "previous generated unit\n")
    before = _tree(live)
    store = case.root / "state/update-work/render"

    # A fleet still asks for default timers, but its declared job set was
    # torn. Ordinary generate warns and preserves old files in its own tree;
    # an empty scratch render must never become a sealed replacement tree.
    with monkeypatch.context() as patch:
        patch.setattr(config, "_load_system_defaults", lambda: {"defaults": {"jobs": {}}})
        with pytest.raises(PlanError, match="torn declaration"):
            config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    assert _tree(live) == before and not store.exists()

    # Drive the same shared guard's partial-composition branch from the
    # staging boundary, without inventing a second declaration predicate.
    reconcile = composer._reconcile_fleet_job_units

    def shortfall(directory, prefix, composed, expected, *, declaration_torn=False,
                  require_complete=False):
        return reconcile(directory, prefix, set(), max(expected, 1),
                         declaration_torn=declaration_torn,
                         require_complete=require_complete)

    with monkeypatch.context() as patch:
        patch.setattr(composer, "_reconcile_fleet_job_units", shortfall)
        with pytest.raises(PlanError, match="partial composed set"):
            config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    assert _tree(live) == before and not store.exists()

    # An explicit opt-out is a genuine teardown and may replace the timer tree.
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text().replace(
        "system_defaults:\n", "system_defaults:\n    timers: false\n", 1))
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    staged = _files(plan, _changes(plan)[live])
    assert "com.primary.keepalive.timer" not in staged
    assert composer.job_failed_template("com.primary") not in staged
    current = snapshot_from_plan(plan, case.package.installation, plan.revision)
    assert _compare_staged_git_units(current, plan, "Linux", installation=case.package.installation,
                                     current_fingerprint=current["fingerprint"],
                                     render_fingerprint=plan.fingerprint) == "same"
    assert _tree(live) == before


def test_stage_freezes_overlay_skill_bytes_and_refuses_changed_inputs(staging_case):
    case = staging_case
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    destination = case.paths.bot_runtime("primary-worker") / ".claude/skills"
    change = _changes(plan)[destination]
    frozen = _files(plan, change)
    assert change.after["files"]["stage-skill/scripts/run.sh"]["mode"] == 0o755
    plan.check_fresh()

    source = case.root / "library/skills/stage-skill/scripts/run.sh"
    source.write_text("#!/bin/sh\necho changed\n")
    assert _files(read_rendered(case.root, plan.fingerprint), change) == frozen
    assert frozen["stage-skill/scripts/run.sh"] == b"#!/bin/sh\necho original\n"
    assert not destination.exists()
    with pytest.raises(PlanError, match="configuration input changed"):
        plan.check_fresh()


@pytest.mark.pin("the skill links that leave library/skills/", steps="the note and the expected list in the test itself")
def test_each_skill_link_beside_its_directory_resolves_in_a_bot_copy(staging_case):
    """A skill's link to a file beside its own directory, a shared partial
    (../_<name>.md), names the same bytes in a bot's copy as in library/skills/,
    for every skill the library ships (#2608). A link out of library/skills/
    names nothing in any copy, so the known ones are counted (#2633)."""
    case = staging_case
    library = case.package.library / "skills"
    root = library.resolve()
    skills = sorted(path.parent.name for path in library.glob("*/SKILL.md"))
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text().replace(
        "skills: [stage-skill]", f"skills: [{', '.join(skills)}]"))
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    staged = _files(plan, _changes(plan)[case.paths.bot_runtime("primary-worker") / ".claude/skills"])
    checked, outside = [], []
    for name in sorted(staged):
        if not name.endswith(".md") or "/" not in name:
            continue  # a shared partial is not a skill's own text
        source = library / name
        own = root / name.split("/")[0]
        for target in re.findall(r"\]\(<?([^)>\s#]+)", source.read_text()):
            linked = (source.parent / target).resolve()
            if not linked.is_relative_to(root):
                outside.append((name, target))
                continue
            if linked.is_relative_to(own):
                continue  # copied with its skill, a URL included
            key = linked.relative_to(root).as_posix()
            assert "/" not in key and key.startswith("_"), (
                f"{name} links {target}: beside its directory a skill links only a shared partial")
            assert linked.is_file(), f"{name} links {target}, which library/skills/ lacks"
            assert staged.get(key) == linked.read_bytes(), f"{name} links {target}, which a bot's copy lacks"
            assert str(library / key) in plan.inputs
            checked.append(key)
    assert checked, "no skill links a file beside its own directory, so this checked nothing"
    assert outside == [], (
        f"a link out of library/skills/ names nothing in a bot's copy (#2633): {outside}")


@pytest.mark.parametrize("edit", ["bytes", "mode", "membership", "partial"])
def test_skill_copy_uses_the_files_and_modes_it_fingerprinted(staging_case, monkeypatch, edit):
    """A save and restore between capture and freeze must never reach a bot."""
    case = staging_case
    skills = case.root / "library/skills"
    source = skills / "stage-skill"
    item = source / "scripts/run.sh"
    extra = source / "scripts/transient"
    if edit == "partial":
        source = item = _write(skills / "_shared.md", "Shared steps.\n")
        item.chmod(0o600)
    captured, mode = item.read_bytes(), item.stat().st_mode & 0o777
    record, stage = ConfigPlanBuilder.input, ConfigPlanBuilder.tree
    pending = False
    copies = 0

    def save_after_capture(builder, path, **kwargs):
        nonlocal pending
        result = record(builder, path, **kwargs)
        if path == source:
            pending = True
            if edit == "bytes":
                item.write_bytes(b"#!/bin/sh\necho changed\n")
            elif edit == "membership":
                extra.write_bytes(b"transient")
            else:
                item.chmod(0o700)
        return result

    def restore_before_freeze(builder, target, files):
        nonlocal pending, copies
        if pending:
            item.write_bytes(captured)
            item.chmod(mode)
            extra.unlink(missing_ok=True)
            pending = False
            copies += 1
        stage(builder, target, files)

    monkeypatch.setattr(ConfigPlanBuilder, "input", save_after_capture)
    monkeypatch.setattr(ConfigPlanBuilder, "tree", restore_before_freeze)
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    assert copies == (2 if edit == "partial" else 1)
    plan.check_fresh()
    change = _skills_copy(case, plan)
    name = item.relative_to(skills).as_posix()
    assert _files(plan, change)[name] == captured
    assert change.after["files"][name]["mode"] == mode
    assert "stage-skill/scripts/transient" not in change.after["files"]


def test_skill_copy_keeps_link_names_and_reads_the_recorded_target(staging_case):
    case = staging_case
    source = case.root / "library/skills/stage-skill"
    (source / "alias").symlink_to("scripts")
    (source / "linked.sh").symlink_to("alias/run.sh")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    change = _skills_copy(case, plan)
    files = _files(plan, change)
    for name in ("stage-skill/alias/run.sh", "stage-skill/linked.sh"):
        assert files[name] == files["stage-skill/scripts/run.sh"]
        assert change.after["files"][name]["mode"] == 0o755


@pytest.mark.parametrize("direct_first", [False, True])
def test_selected_skill_binds_the_destination_of_a_nested_link(tmp_path, direct_first):
    # The relay sits outside the skill tree. Only the resolved location
    # changes, which determines whether staging preserves a committed mode.
    skill = tmp_path / "library/skill"
    inside = _write(skill / "run.sh", "same")
    outside = _write(tmp_path / "other.sh", "same")
    relay = tmp_path / "relay"
    relay.symlink_to(outside)
    (skill / "alias").symlink_to(relay)
    builder = ConfigPlanBuilder(tmp_path, effects={})
    if direct_first:
        builder.input_asset(skill / "alias")
    linked = builder.input_assets(skill)["alias"]
    assert linked.resolved == outside
    # The same link can also be selected separately as a shared partial.
    assert builder.input_asset(skill / "alias") == linked
    plan = builder.freeze("a" * 40)
    # The predecessor compares these recursive nodes exactly before cutover.
    nested = plan.inputs[str(skill)]["state"]["node"]["entries"]["alias"]
    assert set(nested) == {"kind", "target", "content"}
    assert plan.inputs[str(skill / "alias")]["state"]["resolved"] == str(outside)
    plan.check_fresh()
    relay.unlink()
    relay.symlink_to(inside)
    with pytest.raises(ConfigInputChanged):
        plan.check_fresh()
    relay.unlink()
    relay.symlink_to(outside)
    plan.check_fresh()


def test_selected_root_link_cannot_record_one_origin_and_read_another(tmp_path, monkeypatch):
    first = _write(tmp_path / "first.md", "same")
    second = _write(tmp_path / "second.md", "same")
    relay = tmp_path / "relay"
    relay.symlink_to(first)
    source = tmp_path / "partial.md"
    source.symlink_to(relay)
    resolve = Path.resolve

    def retarget(node, *args, **kwargs):
        target = resolve(node, *args, **kwargs)
        if node == source and target == first:
            relay.unlink()
            relay.symlink_to(second)
        return target

    monkeypatch.setattr(Path, "resolve", retarget)
    with pytest.raises(ConfigInputChanged, match="link changed during capture"):
        ConfigPlanBuilder(tmp_path, effects={}).input_asset(source)


def test_selected_partial_records_the_parent_opened_before_a_redirect(tmp_path, monkeypatch):
    first = _write(tmp_path / "first/_shared.md", "same")
    second = _write(tmp_path / "second/_shared.md", "same")
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    (overlay / "skills").symlink_to(first.parent)
    builder = ConfigPlanBuilder(tmp_path, effects={})
    builder.input(overlay)
    fdopen = os.fdopen

    def redirect(fd, *args, **kwargs):
        first.parent.rename(tmp_path / "saved")
        first.parent.symlink_to(second.parent)
        return fdopen(fd, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", redirect)
        asset = builder.input_asset(overlay / "skills/_shared.md")
    assert asset.resolved == first and asset.content == second.read_bytes()
    with pytest.raises(ConfigInputChanged):
        builder.freeze("a" * 40)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list a search-only directory")
def test_selected_skill_can_read_a_known_file_through_a_search_only_directory(tmp_path):
    target = _write(tmp_path / "external/run.sh", "selected")
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "helper").symlink_to(target)
    target.parent.chmod(0o100)
    try:
        with pytest.raises(PermissionError):
            os.listdir(target.parent)
        builder = ConfigPlanBuilder(tmp_path, effects={})
        asset = builder.input_assets(skill)["helper"]
        assert asset.content == b"selected"
        assert asset.resolved == target
        builder.freeze("a" * 40).check_fresh()
    finally:
        target.parent.chmod(0o700)


def test_capture_refuses_redirected_parent_of_resolved_target(tmp_path, monkeypatch):
    source = tmp_path / "skill"
    source.mkdir()
    selected = _write(tmp_path / "library/scripts/run.sh", "same")
    other = _write(tmp_path / "external/scripts/run.sh", "same")
    (source / "alias").symlink_to(selected)
    library = tmp_path / "library"
    saved = tmp_path / "saved"
    lstat = Path.lstat

    def redirect_before_stat(node):
        if node == selected and not saved.exists():
            library.rename(saved)
            library.symlink_to(other.parents[1])
        return lstat(node)

    monkeypatch.setattr(Path, "lstat", redirect_before_stat)
    with pytest.raises(PlanError):
        ConfigPlanBuilder(tmp_path, effects={}).input_assets(source)
    assert saved.exists()


def test_asset_capture_refuses_a_replacement_even_with_matching_bytes(tmp_path, monkeypatch):
    asset = _write(tmp_path / "skill.md", "Shared instructions.\n")
    replacement = _write(tmp_path / "new.md", asset.read_text())
    lstat = Path.lstat

    def replace_after_stat(node):
        info = lstat(node)
        if node == asset:
            replacement.replace(asset)
        return info

    monkeypatch.setattr(Path, "lstat", replace_after_stat)
    with pytest.raises(ConfigInputChanged, match="changed during capture"):
        ConfigPlanBuilder(tmp_path, effects={}).input_asset(asset)


def test_replaced_partial_is_rejected_before_reading_a_directory(staging_case, monkeypatch):
    case = staging_case
    directory = case.root.parent / "replaced"
    unexpected = _write(directory / "unexpected", "Not a partial.\n")
    link = case.root.parent / "_partial.md"
    link.symlink_to(directory)
    monkeypatch.setattr(Paths, "skill_partials", lambda paths: {link.name: link})
    read = Path.read_bytes

    def guarded(path):
        assert path.resolve() != unexpected.resolve()
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    with pytest.raises(ConfigInputChanged, match="changed type"):
        config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)


def test_every_bot_copy_holds_every_shared_partial(staging_case):
    """A flat _<name>.md at the top of a skills library is a shared partial.
    Every bot's copy holds each one beside its skills, a fleet's own before
    the library's of the same name, and no other library file goes there."""
    case = staging_case
    skills = case.root / "library/skills"
    _write(skills / "_stage-steps.md", "Shared stage steps.\n")
    _write(skills / "_telegram-formatting.md", "This fleet's own formatting.\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    changes = _changes(plan)
    for bot in ("primary-worker", "primary-manager"):
        staged = _files(plan, changes[case.paths.bot_runtime(bot) / ".claude/skills"])
        assert staged["_stage-steps.md"] == b"Shared stage steps.\n"
        assert staged["_telegram-formatting.md"] == b"This fleet's own formatting.\n"
        assert "README.md" not in staged


def test_a_staged_partial_keeps_the_mode_of_the_file_it_copies(staging_case):
    """A partial is staged with the mode of its source, as a skill's own files
    are: in every bot's copy an owner-only partial stays owner-only and a
    runnable one stays runnable (#2637)."""
    case = staging_case
    skills = case.root / "library/skills"
    _write(skills / "_private-steps.md", "Owner-only steps.\n").chmod(0o600)
    _write(skills / "_runnable-steps.md", "Runnable steps.\n").chmod(0o755)
    shipped = case.package.library / "skills/_telegram-formatting.md"
    want = {"_private-steps.md": 0o600, "_runnable-steps.md": 0o755,
            shipped.name: shipped.stat().st_mode & 0o777}
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    for bot in ("primary-worker", "primary-manager"):
        files = _skills_copy(case, plan, bot).after["files"]
        assert {name: oct(files[name]["mode"]) for name in want} == {
            name: oct(mode) for name, mode in want.items()}, bot


@pytest.mark.parametrize("leaf", ["_hidden", "_dir.md"],
                         ids=["leading-underscore", "named-like-a-partial"])
def test_a_skill_directory_with_an_underscore_name_is_staged_as_a_skill(staging_case, leaf):
    """Only a flat _<name>.md file at the top of a skills library is a shared
    partial. A skill directory whose name starts with an underscore, even one
    named like a partial, is staged with its files as any skill is (#2637)."""
    case = staging_case
    text = f"---\nname: {leaf}\n---\n# {leaf}\n"
    _write(case.root / "library/skills" / leaf / "SKILL.md", text)
    manifest = case.paths.fleet_yaml
    manifest.write_text(manifest.read_text().replace(
        "skills: [stage-skill]", f"skills: [stage-skill, {leaf}]"))
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    staged = _files(plan, _skills_copy(case, plan))
    assert staged[f"{leaf}/SKILL.md"] == text.encode()
    assert leaf not in staged  # no file of that name beside the skills
    assert "_telegram-formatting.md" in staged  # the partials are staged beside it


def test_a_text_file_beside_the_partials_is_not_staged(staging_case):
    """A flat file at the top of a skills library is a shared partial only when
    it is _<name>.md: an _<name>.txt beside the partials is not staged (#2637)."""
    case = staging_case
    skills = case.root / "library/skills"
    _write(skills / "_stage-steps.md", "Shared stage steps.\n")
    _write(skills / "_notes.txt", "Notes that are not a partial.\n")
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    for bot in ("primary-worker", "primary-manager"):
        staged = _files(plan, _skills_copy(case, plan, bot))
        assert staged["_stage-steps.md"] == b"Shared stage steps.\n"
        assert "_notes.txt" not in staged
        assert all(re.fullmatch(r"_[^/]+\.md", name) for name in staged if "/" not in name)


def test_stage_requires_local_coverage_and_includes_explicit_external_fleet(staging_case, tmp_path):
    case = staging_case
    local = _fleet(case.root, case.root / "local/local-team", "local-team", case.package)
    external = _fleet(case.root, tmp_path / "vault/fleets/external-team", "external-team", case.package)
    store = case.root / "state/update-work/render"
    before = (_tree(case.root, excluding=store), _tree(external.fleet_config_dir), _tree(Path.home()))
    with pytest.raises(PlanError, match="omits local fleet declarations"):
        config_staging.render_git_configuration([case.paths, external], revision=case.package.source_revision)
    assert not store.exists()

    plan = config_staging.render_git_configuration([external, case.paths, local], revision=case.package.source_revision)

    assert (_tree(case.root, excluding=store), _tree(external.fleet_config_dir), _tree(Path.home())) == before
    assert plan.fleets == ("external-team", "local-team", "primary")
    changes = _changes(plan)
    for paths, name in ((case.paths, "primary"), (local, "local-team"), (external, "external-team")):
        assert plan.effects["fleet_manifests"][name] == str(paths.fleet_yaml)
        assert paths.bot_runtime(f"{name}-worker") / "bot.conf" in changes
        assert paths.runtime_fleet / "timers" in changes
    host = case.root / "runtime/_host"
    handles = plan.content(changes[host / "bot-handles"]).decode().splitlines()
    assert set(handles) == {f"{name}-{role}" for name in plan.fleets for role in ("manager", "worker")}
    assert set(plan.content(changes[host / "mention-allowlist"]).decode().splitlines()) == {
        f"{name}-human" for name in plan.fleets}
    plan.check_fresh()


def test_an_empty_plan_renders_the_computers_host_resources_only(staging_case):
    """A computer started with no team renders its own host jobs and nothing of any team."""
    case = staging_case
    case.paths.fleet_yaml.unlink()
    with pytest.raises(PlanError, match="select the declared host fleets"):
        config_staging.render_git_configuration([], revision=case.package.source_revision)
    with pytest.raises(PlanError, match="exact candidate installation"):
        config_staging.render_git_configuration([], revision="b" * 40, root=case.root, package=case.package)
    plan = config_staging.render_git_configuration([], revision=case.package.source_revision,
                                                   root=case.root, package=case.package)
    host = case.root / "runtime/_host"
    assert plan.fleets == () and plan.effects["fleet_sources"] == {} and plan.effects["restart_bots"] == []
    assert {Path(change.target) for change in plan.changes} == {host / "timers", host / "bot-handles",
                                                                host / "mention-allowlist"}
    assert plan.content(_changes(plan)[host / "bot-handles"]) == b""
    units = _units(case, plan, "Linux")
    assert units and {declaration.scope for declaration, _ in units} == {"host"}
    current = snapshot_from_plan(plan, case.package.installation, plan.revision)
    assert current["fleets"] == {}
    result = _compare_staged_policy(current, plan, installation=case.package.installation,
                                    current_fingerprint=current["fingerprint"], render_fingerprint=plan.fingerprint)
    assert result == _UNKNOWN_POLICY


@pytest.mark.parametrize("where", ["root", "local"])
def test_an_empty_plan_still_refuses_a_team_file_on_disk(staging_case, where):
    case = staging_case
    if where == "local":
        case.paths.fleet_yaml.unlink()
        _fleet(case.root, case.root / "local/forgotten", "forgotten", case.package)
    with pytest.raises(PlanError, match="omits local fleet declarations"):
        config_staging.render_git_configuration([], revision=case.package.source_revision,
                                                root=case.root, package=case.package)
    assert not (case.root / "state/update-work/render").exists()


def test_a_team_plan_renders_the_same_with_the_computer_named(staging_case):
    """Naming the root and package explicitly changes nothing for a computer with a team."""
    case = staging_case
    implicit = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    shutil.rmtree(implicit.directory)
    explicit = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision,
                                                       root=case.root, package=case.package)
    assert explicit.fleets == implicit.fleets and explicit.effects == implicit.effects

    def outputs(plan):
        # composed.json is a compose-time snapshot: it carries the second it was
        # written, so two renders differ there and nowhere else.
        return [(change.target, change.after) for change in plan.changes
                if Path(change.target).name != "composed.json"]

    assert [change.target for change in explicit.changes] == [change.target for change in implicit.changes]
    assert any(Path(change.target).name == "composed.json" for change in explicit.changes)
    assert outputs(explicit) == outputs(implicit)
    other = replace(case.package, source_revision="b" * 40)
    with pytest.raises(PlanError):
        config_staging.render_git_configuration([case.paths], revision="b" * 40, root=case.root, package=other)


@pytest.mark.parametrize("model,installed", [(None, "sonnet"), ("opus", "sonnet"), ("haiku", "haiku")])
def test_the_staged_checkin_copy_is_translated_for_claude_and_never_forces_a_bot_up(
        staging_case, model, installed):
    """Managed Git delivery copies skills into each bot: the check-in copy turns
    the library's `model_tier: light` and `context: fork` into the Claude Code
    fields, on the bot's own model when that is cheaper. A skill without the
    neutral keys keeps its bytes."""
    from claudlobby.loader import parse_frontmatter
    case = staging_case
    manifest = case.paths.fleet_yaml
    text = manifest.read_text().replace("skills: [stage-skill]", "skills: [stage-skill, checkin]")
    if model:
        text = text.replace("      skills: [stage-skill, checkin]\n",
                            f"      skills: [stage-skill, checkin]\n      model: {model}\n")
    manifest.write_text(text)
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    staged = _files(plan, _skills_copy(case, plan))
    library = (case.package.library / "skills/checkin/SKILL.md").read_bytes()
    fm, _body = parse_frontmatter(staged["checkin/SKILL.md"].decode())
    assert (fm["model"], fm["context"], fm["background"]) == (installed, "fork", False)
    assert "model_tier" not in fm
    written = f"model: {installed}\ncontext: fork\nbackground: false\n".encode()
    assert staged["checkin/SKILL.md"].replace(written, b"model_tier: light\ncontext: fork\n", 1) == library
    assert staged["stage-skill/SKILL.md"] == (case.root / "library/skills/stage-skill/SKILL.md").read_bytes()
    settings = json.loads(plan.content(_changes(plan)[case.paths.bot_runtime("primary-worker")
                                                    / ".claude/settings.local.json"]))
    # the grants still compose into the session's allow rules, which a fork inherits
    assert "Bash(claudlobby --json --fleet * checkin record *)" in settings["permissions"]["allow"]


def test_a_skill_tier_the_install_cannot_translate_refuses_the_plan(staging_case):
    case = staging_case
    _write(case.root / "library/skills/stage-skill/SKILL.md",
           "---\nname: stage-skill\nmodel_tier: heavy\n---\n# Stage skill\n")
    with pytest.raises(PlanError, match="skill 'stage-skill': model_tier 'heavy'"):
        config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)


def _published_settings(case, previous=None):
    """A committed render, including the registry and native placement the updater supplies."""
    from uuid import uuid4
    from claudlobby.active_config import publish_current_config

    paths, installation = case.paths, case.package.installation
    host = "host_" + "1" * 32
    _write(case.root / "state/host-uid", host + "\n").chmod(0o600)
    actors = {"primary-manager": "actor_" + "3" * 32, "primary-worker": "actor_" + "4" * 32}
    identities = {"schema": 1, "host_uid": host, "fleets": {"primary": {
        "fleet_uid": "fleet_" + "2" * 32, "manager": "primary-manager",
        "manager_uid": actors["primary-manager"], "bots": actors}}}
    supervision = {"manager": "Linux", "domain": "", "directory": str(case.root.parent / "units")}
    if previous is None:
        previous = config_staging.render_git_configuration([paths], revision=case.package.source_revision)
    current = snapshot_from_plan(previous, installation, previous.revision,
                                 identities=identities, supervision=supervision)
    publish_current_config(current, installation=installation, expected_previous=None)
    # This is the only staged file that is also an input of the next render.
    access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
    change = _changes(previous)[access]
    access.parent.mkdir(parents=True, exist_ok=True)
    access.write_bytes(previous.content(change))
    access.chmod(change.after["mode"])
    record = dict(request_id=str(uuid4()), target=previous.revision, candidate_config=current,
                  phase="done", config_fingerprint=previous.fingerprint, config_committed=True,
                  maintenance=False, git_complete=True, finalized=True, health_errors={},
                  restart_notice={"on": True, "job": "in place"})
    return previous, current, record


def _next_settings(case, current, record, previous):
    basis = config_staging._publication_basis(
        case.package.installation, current, record, restart_notice_enrolled=True, package=case.package)
    shutil.rmtree(previous.directory)
    target = replace(case.package, source_revision="b" * 40)
    return config_staging.render_git_configuration(
        [replace(case.paths, package=target)], revision=target.source_revision, published_review=basis)


@pytest.mark.parametrize("projects", [None, b"projects: {}\n"])
def test_software_update_uses_published_declarations(staging_case, monkeypatch, projects):
    case = staging_case
    paths = case.paths
    source, registry = paths.fleet_yaml, paths.projects_yaml
    original = source.read_text().replace("    channels: []", "    channels: []\n    model: sonnet")
    source.write_text(original)
    if projects is not None:
        registry.write_bytes(projects)
    _write(paths.overlay_library / "guardrails/stage-limit.md",
           "---\ntitle: Stage limit\ndescription: Fixture.\n---\n# Stage limit\nReview every change.\n")
    previous, current, record = _published_settings(case)
    pending = original.replace("primary-worker:\n", "primary-worker:\n      model: haiku\n").replace(
        "primary-manager:\n", "primary-manager:\n      guardrails: [stage-limit]\n").replace(
        "primary-human", "pending-human")
    source.write_text(pending)
    registry.write_bytes(b"projects: {}  # pending\n")
    before = _tree(case.root, excluding=previous.directory)
    monkeypatch.setattr(composer, "_git_state", lambda *_: pytest.fail("read pending Git state"))
    plan = _next_settings(case, current, record, previous)
    assert _tree(case.root, excluding=plan.directory) == before
    changes = _changes(plan)
    worker = paths.bot_runtime("primary-worker") / "bot.conf"
    manager = paths.bot_runtime("primary-manager") / "CLAUDE.md"
    assert b"--model sonnet" in plan.content(changes[worker])
    assert b"Review every change." not in plan.content(changes[manager])
    assert plan.content(changes[case.root / "runtime/_host/mention-allowlist"]) == b"primary-human\n"
    stamp = json.loads(plan.content(changes[paths.runtime / "composed.json"]))
    assert stamp["git"] is None
    for path, data in ((source, original.encode()), (registry, projects)):
        assert path not in changes and stamp["files"][path.name]["present"] == (data is not None)
        assert plan.inputs[str(path)]["state"] == path_state(path, source=True)
        assert not (plan.directory / "files" / hashlib.sha256(path.read_bytes()).hexdigest()).exists()
    candidate = snapshot_from_plan(plan, case.package.installation, plan.revision,
                                   identities=current["identities"], supervision=current["supervision"])
    assert candidate["fleets"] == current["fleets"] and candidate["units"] == current["units"]
    record.update(candidate_config=candidate, config_fingerprint=plan.fingerprint, target=plan.revision)
    from claudlobby.active_config import publish_current_config
    publish_current_config(candidate, installation=case.package.installation, expected_previous=current["fingerprint"])
    assert config_staging._publication_basis(case.package.installation, candidate, record,
                                             restart_notice_enrolled=True, package=case.package)["publication"] == candidate["fingerprint"]
    source.write_text(pending + "# later save\n")
    with pytest.raises(ConfigInputChanged, match="input changed"):
        plan.check_fresh()


@pytest.mark.parametrize("change", ["unknown_connector", "overlay", "mount", "access"])
def test_website_upgrade_compares_original_inputs_before_retiring_the_render(staging_case, monkeypatch, change):
    import runpy
    from uuid import uuid4
    from claudlobby import git_update, update_job

    case = staging_case
    source = case.paths.fleet_yaml
    source.write_text(source.read_text().replace("  manager:", "  plugins: {include_defaults: false}\n  manager:"))
    if change == "mount":
        alias = Path.home() / "alias"
        folder = Path.home() / "reports"
        folder.mkdir()
        alias.symlink_to(folder)
        source.write_text(source.read_text().replace(
            "primary-worker:\n", f"primary-worker:\n      mounts: {{files: '{alias}'}}\n"))
        link = case.paths.bot_runtime("primary-worker") / "mounts/files"
        link.parent.mkdir(parents=True)
        link.symlink_to(alias)
    install = case.package.installation
    work = case.root / "state/update-work"
    request = str(uuid4())
    prior = work / ("candidate-" + request)
    defaults = "host:\n  jobs:\n    disk-monitor:\n      schedule: '*-*-* 05:00:00'\n      randomized_delay: 600\n"
    system = _write(install.source / "claudlobby/system.yaml", defaults)
    _write(Path.home() / ".claude/settings.json",
           '{"skipAutoPermissionPrompt": true, "skipDangerousModePermissionPrompt": true}\n')
    builder = ConfigPlanBuilder(case.root, effects={})
    config_staging._render_configuration([case.paths], builder, root=case.root, package=case.package,
                                         log=lambda *_: None, validation_warning=None, declaration_edit=None)
    # The old render had one input fingerprint and no per-file inventory.
    builder.effects.pop("local_files", None)
    assert "accounts_after_start" not in builder.effects
    # The previous release counted package assets alongside the local inputs.
    original = builder.effects["settings_proof"]["inputs"]
    builder.input(_write(prior / "claudlobby/system.yaml", defaults))
    asset = _write(prior / "library/example.md", "previous version")
    builder.input(asset)
    builder.effects["settings_proof"]["inputs"] = hashlib.sha256(asset.read_bytes()).hexdigest()
    if change == "unknown_connector":
        builder.effects["settings_proof"]["connectors"] = None
    previous, current, record = _published_settings(case, builder.freeze(git_update._WEBSITE_PREDECESSOR))
    record.update(request_id=request, candidate_source=str(prior), native_install_directory=str(work / "units"))
    store = SimpleNamespace(installation=install, root=case.root, work=work)
    reader = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/first-upgrade.py"))["website_basis"]
    monkeypatch.setattr(update_job, "observe_restart_notice", lambda *_: False)
    with pytest.raises(PlanError, match="restart notice"):
        reader(store, record, current, case.package)
    monkeypatch.setattr(update_job, "observe_restart_notice", lambda *_: True)
    if change == "unknown_connector":
        with pytest.raises(ValueError, match="connectors unknown") as refused:
            reader(store, record, current, case.package)
        assert "Keep the original publication" in str(refused.value)
        assert "config apply" not in str(refused.value) and "host update apply" not in str(refused.value)
        assert read_rendered(case.root, previous.fingerprint).fingerprint == previous.fingerprint
        return
    system.write_text(defaults.replace("05:00", "06:00"))
    with pytest.raises(ValueError, match="original host defaults"):
        reader(store, record, current, case.package)
    system.write_text(defaults)
    basis = reader(store, record, current, case.package)
    assert basis["settings"] == dict(previous.effects["settings_proof"], inputs=original)
    assert basis["host_defaults"] == {"disk-monitor": {"schedule": "*-*-* 05:00:00", "randomized_delay": 600}}
    assert basis["restart_notice"] is True and basis["resources"] == {}
    # This input is owned by the team. Package translation must not hide a later edit.
    if change == "mount":
        alias.unlink()
        alias.symlink_to(case.root)
    elif change == "access":
        access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
        access.write_bytes(access.read_bytes() + b"\n")
    else:
        _write(case.paths.overlay_library / "expertise/stage-role.md", "# Stage role\nNew local text.\n")
    from claudlobby.update_entry import _render_candidate
    candidate = dict(before=previous.revision, target=case.package.source_revision,
                     update_intent="software", publication_basis=basis)
    with pytest.raises(ConfigInputChanged, match="local files changed") as refused:
        _render_candidate(store, candidate, case.package)
    assert "first-upgrade installer" in str(refused.value)
    assert "host update apply" not in str(refused.value) and "config apply" not in str(refused.value)
    assert read_rendered(case.root, previous.fingerprint).fingerprint == previous.fingerprint


@pytest.mark.parametrize("edited", [False, True])
def test_software_binds_linked_declarations_to_the_published_bytes(staging_case, tmp_path, edited):
    case = staging_case
    previous, current, record = _published_settings(case)
    source, registry = case.paths.fleet_yaml, case.paths.projects_yaml
    external = source.rename(tmp_path / "authored.yaml")
    source.symlink_to(external)
    registry.symlink_to(tmp_path / "absent.yaml")
    if edited:
        external.write_text(external.read_text() + "# pending\n")
        with pytest.raises(ConfigInputChanged, match="linked declaration differs"):
            _next_settings(case, current, record, previous)
        assert external.read_text().endswith("# pending\n")
    else:
        plan = _next_settings(case, current, record, previous)
        plan.check_fresh()
        candidate = snapshot_from_plan(plan, case.package.installation, plan.revision,
                                       identities=current["identities"], supervision=current["supervision"])
        assert candidate["fleets"] == current["fleets"]
        source.unlink()
        source.symlink_to(_write(tmp_path / "same-bytes.yaml", external.read_text()))
        with pytest.raises(ConfigInputChanged, match="input changed"):
            plan.check_fresh()
    assert source.is_symlink() and registry.is_symlink() and not registry.exists()


@pytest.mark.parametrize("cross_team", [False, True])
def test_linked_projects_cannot_depend_on_generated_files(staging_case, tmp_path, monkeypatch, cross_team):
    case = staging_case
    external = _fleet(case.root, tmp_path / "other", "other", case.package)
    paths = [case.paths, external]
    previous = config_staging.render_git_configuration(paths, revision=case.package.source_revision)
    current = snapshot_from_plan(previous, case.package.installation, previous.revision)
    monkeypatch.setattr(config_staging, "read_current_config", lambda *a, **kw: current)
    # The linked declaration sorts first. Even a dangling link can become live on publication.
    target = external if cross_team else case.paths
    generated = target.bot_runtime("other-worker" if cross_team else "primary-worker") / ".claude/skills/later.md"
    case.paths.projects_yaml.symlink_to(generated)
    for intent in ("settings", "software"):
        basis = {"publication": current["fingerprint"], "revision": previous.revision} if intent == "software" else None
        with pytest.raises(PlanError, match="linked declaration points into managed files"):
            config_staging.render_git_configuration(paths, revision=previous.revision,
                                                    update_intent=intent, published_review=basis)
        assert not generated.exists() and case.paths.projects_yaml.readlink() == generated


@pytest.mark.parametrize("destination", ["file", "parent", "alias"])
def test_settings_cannot_populate_a_dangling_projects_link_with_channel_access(staging_case, destination):
    case = staging_case
    source = case.paths.fleet_yaml
    source.write_text(source.read_text().replace("  manager:", "  plugins: {include_defaults: false}\n  manager:"))
    access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
    target = {"file": access, "parent": access.parent, "alias": access.with_name("Access.json")}[destination]
    assert not target.exists()
    case.paths.projects_yaml.symlink_to(target)
    with pytest.raises(PlanError, match="linked declaration points into managed files"):
        config_staging.render_git_configuration([case.paths], revision=case.package.source_revision,
                                                update_intent="settings")
    assert not target.exists() and case.paths.projects_yaml.readlink() == target


def test_interrupted_retirement_protects_a_new_link_into_the_render(staging_case):
    from claudlobby.git_update import UpdateError
    from claudlobby.update_entry import _retire_render

    case = staging_case
    previous, _, record = _published_settings(case)
    store = SimpleNamespace(installation=case.package.installation, root=case.root, work=previous.directory.parent)

    def interrupted(saved):
        assert saved["render_retirement"]["fingerprint"] == previous.fingerprint
        raise InterruptedError

    store.save = interrupted
    with pytest.raises(InterruptedError):
        _retire_render(store, record, previous.fingerprint, "completed")
    source = case.paths.fleet_yaml
    kept = source.rename(source.with_name("kept.yaml"))
    blob = previous.directory / "files" / hashlib.sha256(kept.read_bytes()).hexdigest()
    alias = previous.directory.with_name("Render") / "files" / blob.name
    source.symlink_to(alias if alias.exists() else blob)
    with pytest.raises(UpdateError, match="linked declaration depends"):
        _retire_render(store, record, previous.fingerprint, "completed")
    assert source.read_bytes() == kept.read_bytes()
    source.unlink()
    source.symlink_to(kept)
    _retire_render(store, record, previous.fingerprint, "completed")
    assert not previous.directory.exists() and source.readlink() == kept


def test_settings_refuse_an_unverifiable_mount_before_publication(staging_case):
    paths = staging_case.paths
    parent = _write(Path.home() / "not-a-folder", "ordinary file")
    source = paths.fleet_yaml
    source.write_text(source.read_text().replace(
        "  manager:", "  plugins: {include_defaults: false}\n  manager:").replace(
        "primary-worker:\n", f"primary-worker:\n      mounts: {{files: '{parent}/reports'}}\n"))
    with pytest.raises(ConfigInputChanged, match="mount destination.*take the mount out.*config apply"):
        config_staging.render_git_configuration([paths], revision=staging_case.package.source_revision,
                                                update_intent="settings")
    assert not (paths.bot_runtime("primary-worker") / "mounts/files").is_symlink()


@pytest.mark.parametrize("retarget", ["before", "outside", "after", "dangling"])
def test_software_update_binds_mount_destination(staging_case, retarget):
    case, paths = staging_case, staging_case.paths
    first, second, alias = (Path.home() / name for name in ("first", "second", "alias"))
    if retarget != "dangling":
        first.mkdir()
    second.mkdir()
    alias.symlink_to(first)
    source = paths.fleet_yaml
    source.write_text(source.read_text().replace(
        "primary-worker:\n", f"primary-worker:\n      mounts: {{files: '{alias}'}}\n"))
    link = paths.bot_runtime("primary-worker") / "mounts/files"
    if retarget in {"before", "outside"}:
        link.parent.mkdir(parents=True)
        link.symlink_to(alias)
    previous, current, record = _published_settings(case)
    if link.is_symlink():
        alias.unlink()
        alias.symlink_to(second if retarget == "before" else case.root)
        said = "Changed" if retarget == "before" else "take the mount out .*config apply. Left out"
        with pytest.raises(ConfigInputChanged, match=f"local files changed.*{said}: .*/mounts/files -> {alias}"):
            _next_settings(case, current, record, previous)
        assert link.readlink() == alias
    else:
        # The mount source must be checked even before its link is installed.
        if first.exists():
            _write(first / "mutable", "working data")
        plan = _next_settings(case, current, record, previous)
        assert _changes(plan)[link].after == {"kind": "symlink", "target": str(alias)}
        assert plan.effects["settings_proof"] == previous.effects["settings_proof"]
        plan.check_fresh()
        alias.unlink()
        alias.symlink_to(second)
        with pytest.raises(ConfigInputChanged, match="mount destination changed"):
            plan.check_fresh()


@pytest.mark.parametrize("unexpected", [None, "retired", "new"])
def test_software_update_after_mount_removal(staging_case, unexpected):
    from claudlobby.config_install import apply_publication, prepare_publication

    case, paths = staging_case, staging_case.paths
    mounts = paths.bot_runtime("primary-worker") / "mounts"
    mounts.mkdir(parents=True)
    retired = mounts / "retired"
    retired.symlink_to(case.root / "old-target")
    previous = config_staging.render_git_configuration([paths], revision=case.package.source_revision)
    assert _changes(previous)[retired].after == {"kind": "absent"}
    operation = dict(phase="publish", maintenance=True, target=previous.revision,
                     config_fingerprint=previous.fingerprint)
    store = SimpleNamespace(root=case.root, work=previous.directory.parent,
                            load=lambda: operation, save=operation.update)
    prepare_publication(previous, store)
    assert apply_publication(previous, store) == "applied"
    assert path_state(retired)["node"] == {"kind": "absent"}
    previous, current, record = _published_settings(case, previous)
    pending = paths.fleet_yaml.read_text().replace(
        "primary-worker:\n", "primary-worker:\n      model: haiku\n").replace(
        "primary-manager:\n", "primary-manager:\n      guardrails: [verify-rollout]\n")
    paths.fleet_yaml.write_text(pending)
    if unexpected:
        (mounts / unexpected).symlink_to(case.root / "old-target")
        with pytest.raises(ConfigInputChanged, match="outputs changed"):
            _next_settings(case, current, record, previous)
        assert (mounts / unexpected).is_symlink()
    else:
        plan = _next_settings(case, current, record, previous)
        assert retired not in _changes(plan)
        assert plan.effects["settings_proof"] == previous.effects["settings_proof"]
    assert paths.fleet_yaml.read_text() == pending


@pytest.mark.parametrize("change, category", [
    ("policy", "local files changed.*stage-role.md"), ("mode", "local files changed.*stage-role.md"),
    ("switch", "switches changed"), ("withdrawn", "launch unknown"), ("notice", "restart notice"),
    ("access", "local files changed.*access.json"), ("access policy", "local files changed.*access.json"),
    ("symlink", "linked declaration differs from its publication"),
    ("new team", "omits local"), ("sync", "input changed")])
def test_software_update_requires_equal_settings(staging_case, monkeypatch, change, category):
    case = staging_case
    previous, current, record = _published_settings(case)
    paths = case.paths
    source = paths.fleet_yaml
    source.write_text(source.read_text().replace("primary-worker:\n", "primary-worker:\n      model: haiku\n"))
    rule = paths.overlay_library / "expertise/stage-role.md"
    if change == "policy":
        rule.write_text(rule.read_text() + "Changed under the same name.\n")
    elif change == "mode":
        rule.chmod(0o750)
    elif change == "switch":
        (paths.root / ".env").write_text("PLANE_EMIT_DISABLED=0\n")
    elif change == "withdrawn":
        original = composer._claude_flags
        monkeypatch.setattr(composer, "_claude_flags", lambda bot: [
            flag.replace("acceptEdits", "plan") for flag in original(bot)])
    elif change == "notice":
        config.host_override_path().write_text("host:\n  jobs:\n    update-restart-notice: {enroll: false}\n")
    elif change.startswith("access"):
        access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
        # What the team's file sets there goes back with every render.
        ours = {"dmPolicy": "pairing"} if change == "access policy" else {"pending": {"new": {}}}
        access.write_text(json.dumps({**json.loads(access.read_bytes()), **ours}))
    elif change == "symlink":
        paths.projects_yaml.symlink_to(_write(paths.root / "another", "projects: {}\n"))
    elif change == "new team":
        _write(case.root / "local/other/fleet.yaml", "fleet: {}\n")
    elif change == "sync":
        validate = config_staging.validate

        def save_during_render(*args, **kwargs):
            result = validate(*args, **kwargs)
            source.write_text(source.read_text() + "# saved during render\n")
            return result

        monkeypatch.setattr(config_staging, "validate", save_during_render)
    pending = source.read_bytes()
    with pytest.raises(PlanError, match=category) as refused:
        _next_settings(case, current, record, previous)
    if change == "symlink":
        assert isinstance(refused.value, ConfigInputChanged) and refused.value.path == str(paths.projects_yaml)
        assert paths.projects_yaml.readlink() == paths.root / "another"
        assert paths.projects_yaml.read_bytes() == b"projects: {}\n"
    assert not previous.directory.exists()
    assert source.read_bytes() == pending + (b"# saved during render\n" if change == "sync" else b"")


def test_a_changed_access_file_of_a_channel_can_be_approved(staging_case):
    """The review doesn't also name it among the generated files that a yes puts right."""
    from claudlobby.config_install import outputs_put_right

    case, source = staging_case, staging_case.paths.fleet_yaml
    source.write_text(source.read_text().replace("  manager:", "  plugins: {include_defaults: false}\n  manager:"))
    previous, current, _record = _published_settings(case)
    shutil.rmtree(previous.directory)
    access = Path.home() / composer.telegram_channel_rel("primary_worker") / "access.json"
    access.write_text(json.dumps({**json.loads(access.read_bytes()), "pending": {"new": {}}}))
    source.write_text(source.read_text().replace("primary-worker:\n", "primary-worker:\n      model: haiku\n"))
    plan = config_staging.render_git_configuration([case.paths], revision=previous.revision, update_intent="settings")
    changed = [_changes(plan)[path] for path in (access, case.paths.bot_runtime("primary-worker") / "bot.conf")]
    assert all(change.after != _changes(previous)[Path(change.target)].after for change in changed)
    assert [len(outputs_put_right(SimpleNamespace(changes=[change]), current)) for change in changed] == [0, 1]


def test_software_update_takes_what_only_the_version_changes_in_the_generated_files(staging_case, monkeypatch):
    case = staging_case
    previous, current, record = _published_settings(case)
    monkeypatch.setattr(config, "DEFAULT_AUTO_COMPACT_WINDOW", 600000)
    before, after = previous.effects["settings_proof"], _next_settings(case, current, record, previous).effects["settings_proof"]
    assert {key for key in before if before[key] != after[key]} == {"outputs"}


@pytest.mark.parametrize("pinned", [False, True])
def test_software_update_with_package_defaults(staging_case, monkeypatch, pinned):
    case = staging_case
    path = case.paths.fleet_yaml
    doc = yaml.safe_load(path.read_text())
    doc["fleet"].pop("system_defaults")
    if pinned:
        doc["fleet"]["defaults"]["auto_compact_window"] = 700000
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    previous, current, record = _published_settings(case)
    if pinned:
        monkeypatch.setattr(config, "DEFAULT_AUTO_COMPACT_WINDOW", 600000)
    # An unapproved roster change in an existing team cannot add a bot to this release.
    doc["fleet"]["bots"]["pending"] = {"expertise": ["stage-role"]}
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    plan = _next_settings(case, current, record, previous)
    assert plan.effects["settings_proof"] == previous.effects["settings_proof"]
    assert set(plan.effects["bot_paths"]) == {"primary/primary-manager", "primary/primary-worker"}


def test_software_update_across_installed_revisions(staging_case, tmp_path):
    """Each checkout imports its own renderer and defaults. The runtime paths stay fixed."""
    from claudlobby.canary_fixture import _commit, install_fixture
    from tests.test_package_resources import _run

    case = staging_case
    package, source = case.package, case.paths.fleet_yaml
    installation = package.installation
    doc = yaml.safe_load(source.read_bytes())
    del doc["fleet"]["system_defaults"], doc["fleet"]["defaults"]
    source.write_text(yaml.safe_dump(doc, sort_keys=False))
    install_fixture(installation, package, package.system_yaml.parent, package.seeds / "requirements-runtime.lock")
    script = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
os.environ.update(CLAUDLOBBY_INSTALLATION=sys.argv[2], CLAUDLOBBY_ROOT=str(Path.cwd()))
from claudlobby.config_staging import render_git_configuration
from claudlobby.installation import read_installation
from claudlobby.paths import Paths
from claudlobby.resources import get_resources
installation = read_installation(Path(sys.argv[2]))
package = get_resources(installation=installation, checkout=Path(sys.argv[1]))
path = Paths(installation.data_root, package=package)
print(render_git_configuration([path], revision=package.source_revision,
                               published_review=json.loads(sys.argv[3])).fingerprint)
"""

    def render(checkout, basis=None):
        _commit(checkout)
        fingerprint = _run([installation.environment / "bin/python", "-I", "-B", "-c", script, checkout,
                            installation.directory, json.dumps(basis)], case.root)
        return read_rendered(case.root, fingerprint.strip())

    previous, current, record = _published_settings(case, render(installation.source))
    basis = config_staging._publication_basis(installation, current, record, restart_notice_enrolled=True, package=case.package)
    shutil.rmtree(previous.directory)
    checkout = shutil.copytree(installation.source, tmp_path / "candidate")
    command = checkout / "claudlobby/commands/host_update.py"
    command.write_text(command.read_text().replace("tick completed", "tick finished"))
    system = checkout / "claudlobby/system.yaml"
    system.write_text(system.read_text() + "\n# Same settings in the new revision.\n")
    source.write_text(source.read_text().replace("primary-worker:\n", "primary-worker:\n      model: haiku\n"))
    candidate = render(checkout, basis)
    assert candidate.revision != previous.revision
    assert candidate.effects["settings_proof"] == previous.effects["settings_proof"]


def test_selected_sibling_is_used_for_diagnostics_and_isolation(staging_case):
    case, paths = staging_case, staging_case.paths
    other = _fleet(case.root, case.root / "local/other", "other", case.package)
    source = paths.fleet_yaml
    source.write_text(source.read_text().replace("    primary-manager:",
        "    primary-manager:\n      isolation: {shared_config: true}\n      scope: {org: example, repos: [shared]}"))
    item = {"fleet": other.fleet_yaml.read_text(), "projects": "projects: {shared: {title: Shared, repos: [example/shared]}}"}
    selected = {other.fleet_yaml: item, source: {"fleet": source.read_text(), "projects": None}}
    other.fleet_yaml.write_text("not: a fleet\n")
    fleet = config.load_fleet(source)[0]
    report = config_staging.validate(fleet, paths, published=selected)
    assert any("claimed by both" in warning for warning in report.warnings)
    settings = composer.compose_settings_local(fleet.bots["primary-manager"], fleet, paths, published=selected)
    assert any("other-worker" in line for line in settings["permissions"]["deny"])


def test_software_update_requires_the_exact_committed_render(staging_case):
    case = staging_case
    previous, current, record = _published_settings(case)

    def check(enrolled=True):
        return config_staging._publication_basis(case.package.installation, current, record,
                                                 restart_notice_enrolled=enrolled, package=case.package)

    request = record["request_id"]
    record["request_id"] = "missing"
    with pytest.raises(PlanError, match="generation"):
        check()
    record["request_id"] = request
    for enrollment in (False, None):
        with pytest.raises(PlanError, match="restart notice"):
            check(enrollment)
    record["restart_notice"]["job"] = "failed: the update was cut off before that"
    with pytest.raises(PlanError, match="restart notice"):
        check()
    record["restart_notice"]["job"] = "in place"
    record["config_committed"] = False
    with pytest.raises(PlanError, match="generation"):
        check()
    record["config_committed"] = True
    manifest = previous.directory / "render.json"
    original = manifest.read_bytes()
    payload = previous.payload()
    payload["effects"].pop("settings_proof")
    manifest.write_text(json.dumps(payload))
    record["config_fingerprint"] = previous.fingerprint
    with pytest.raises(PlanError, match="unknown"):
        check()
    manifest.write_bytes(original)
    record["config_fingerprint"] = hashlib.sha256(original).hexdigest()
    digest = previous.effects["fleet_sources"]["primary"]["fleet"]["sha256"]
    (previous.directory / "files" / digest).write_bytes(b"truncated")
    with pytest.raises(PlanError, match="staged content"):
        check()


def _publish_mission_snapshot(case):
    from claudlobby.active_config import publish_current_config

    revision = case.package.source_revision
    baseline = config_staging.render_git_configuration([case.paths], revision=revision)
    installation = case.package.installation
    publish_current_config(snapshot_from_plan(baseline, installation, revision),
                           installation=installation, expected_previous=None)


@pytest.mark.parametrize("mission", ["Shared words", "Q", "~"])
def test_short_mission_renders_among_literal_probe_characters(staging_case, mission):
    from claudlobby.mission_edit import preview_mission

    case = staging_case
    _write(case.paths.overlay_templates / "claude.md.j2",
           "Next: X ~ ^ {% if fleet.mission and fleet.mission|length < 25 %}{{ fleet.mission|capitalize }}{% endif %}")
    _publish_mission_snapshot(case)
    assert preview_mission(case.package, "primary", mission, target="team")["instruction_restart"]


@pytest.mark.parametrize("extra,target,said", [
    ("fleet:\n  mission: Old words\n  mission_file: charter.md\n", "team", "mission file"),
    ("  defaults:\n    mission: Old words\n", "bot:primary-worker", "defaults"),
])
def test_going_back_to_no_mission_is_refused_where_the_team_needs_one(staging_case, monkeypatch, extra, target, said):
    from claudlobby import mission_texts
    from claudlobby.mission_edit import MissionError, preview_mission

    case = staging_case
    _write(case.paths.fleet_config_dir / "charter.md", "# Charter\n")
    path = case.paths.fleet_yaml
    path.write_text(path.read_text().replace(extra.splitlines(True)[0], extra, 1))
    _publish_mission_snapshot(case)
    monkeypatch.setattr(mission_texts, "texts", lambda *_: [{"id": "none", "mission": ""}])
    with pytest.raises(MissionError, match=said):
        preview_mission(case.package, "primary", earlier="none", target=target)


@pytest.mark.parametrize("literal", ["Shared words. ", "", None])
def test_team_mission_requires_every_template_to_render_the_edit(staging_case, literal):
    from claudlobby.mission_edit import MissionError, preview_mission

    case = staging_case
    if literal is not None:
        _write(case.paths.overlay_templates / "claude.md.j2",
               literal + "{% if fleet.mission %}Shared words{% endif %}"
               "{% if bot.bot_id != 'primary-worker' %}{{ fleet.mission }}{% endif %}")
    else:
        path = case.paths.fleet_yaml
        path.write_text(path.read_text().replace("fleet:\n", "fleet:\n  mission: >\n    Shared words\n"))
    _publish_mission_snapshot(case)
    if literal is not None:
        with pytest.raises(MissionError, match="does not render"):
            preview_mission(case.package, "primary", "Shared words", target="team")
    else:
        preview = preview_mission(case.package, "primary", "Shared words", target="team")
        assert preview["changed"] and not preview["instruction_restart"]


@pytest.mark.parametrize(("initial_mask", "edit_mask", "other_edit"), [
    (0o077, 0o022, None), (0o022, 0o077, None),
    (0o077, 0o022, "partial_link"), (0o077, 0o022, "skill_link"), (0o077, 0o022, "link_target"),
    (0o077, 0o022, "overlay"), (0o077, 0o022, "overlay_mode"), (0o077, 0o022, "unit"),
])
def test_mission_candidate_renders_proposed_bytes_without_writing_sources(
        staging_case, monkeypatch, initial_mask, edit_mask, other_edit):
    from claudlobby.active_config import publish_current_config
    from claudlobby.git_update import UpdateError
    from claudlobby.mission_edit import MissionError, _digest, check_candidate, preview_mission, replace_mission

    case = staging_case
    # A detached Git checkout can reproduce the same package bytes with
    # different permission bits. Modify only this test's private resource copy.
    library = shutil.copytree(case.package.library, case.root.parent / "package-library")
    case.package = replace(case.package, library=library)
    case.paths = replace(case.paths, package=case.package)
    package_files = [library / "skills/fleet-ops/SKILL.md", library / "skills/_telegram-formatting.md"]
    for file in package_files:
        file.chmod(0o666 & ~initial_mask)
    path = case.paths.fleet_yaml
    original = path.read_text().replace("    primary-worker:", "    engineer:").replace(
        "    primary-manager:\n      expertise: [stage-role]",
        "    primary-manager:\n      expertise: [manager-role]")
    path.write_text(original)
    original = original.encode()
    manager_role = _write(case.root / "library/expertise/manager-role.md", "# Manager role\nReview the team's work.\n")
    revision = case.package.source_revision
    def render(mask, **options):
        original_mask = os.umask(mask)
        try:
            return config_staging.render_git_configuration([case.paths], revision=revision, **options)
        finally:
            os.umask(original_mask)

    from claudlobby.config_install import _materialize, review_nodes

    baseline = render(initial_mask)
    # Model the published destinations as well as the committed ownership record.
    for destination, change in _changes(baseline).items():
        if change.after["kind"] != "directory":
            destination.parent.mkdir(parents=True, exist_ok=True)
            _materialize(destination, review_nodes(change)[1], baseline.blob)
    live = case.paths.bot_runtime("engineer") / "CLAUDE.md"
    installed = live.read_bytes()
    installation = case.package.installation
    current = snapshot_from_plan(baseline, installation, revision)
    publish_current_config(current, installation=installation, expected_previous=None)
    shutil.rmtree(baseline.directory)

    mission = "Review and deliver the assigned inputs."
    before = _tree(case.root)
    preview = preview_mission(case.package, "primary", mission)
    assert preview["new"] == mission and preview["old"] == ""
    assert _tree(case.root) == before
    proposed = replace_mission(original, mission)
    for file in package_files:
        file.chmod(0o666 & ~edit_mask)
    if other_edit == "overlay":
        _write(manager_role, "# Local edit\nUnpublished manager instruction.\n")
        assert preview_mission(case.package, "primary", mission)["new"] == mission
        with pytest.raises(MissionError, match="unpublished instruction changes"):
            preview_mission(case.package, "primary", mission, target="team")
    elif other_edit == "partial_link":
        partial = package_files[1]
        outside = _write(case.root.parent / "outside.md", partial.read_text())
        parked = case.root.parent / "saved.md"
        record, stage = ConfigPlanBuilder.input, ConfigPlanBuilder.tree

        def swap_after_capture(builder, source, **kwargs):
            result = record(builder, source, **kwargs)
            if source == partial:
                partial.rename(parked)
                partial.symlink_to(outside)
            return result

        def restore_after_copy(builder, target, files):
            if parked.exists():
                partial.unlink()
                parked.rename(partial)
            stage(builder, target, files)

        monkeypatch.setattr(ConfigPlanBuilder, "input", swap_after_capture)
        monkeypatch.setattr(ConfigPlanBuilder, "tree", restore_after_copy)
    elif other_edit in {"skill_link", "link_target"}:
        skill = package_files[0]
        if other_edit == "link_target":
            skill = skill.rename(library / "linked.md")
            package_files[0].symlink_to(skill)
        outside = _write(case.root.parent / "outside.md", skill.read_text())
        parked = case.root.parent / "saved.md"
        resolve = Path.resolve

        def swap_during_resolve(node, *args, **kwargs):
            if node != skill:
                return resolve(node, *args, **kwargs)
            # Only origin lookup sees the link. The regular file is back before the read.
            skill.rename(parked)
            skill.symlink_to(outside)
            try:
                return resolve(node, *args, **kwargs)
            finally:
                skill.unlink()
                parked.rename(skill)

        monkeypatch.setattr(Path, "resolve", swap_during_resolve)
        if other_edit == "link_target":
            with pytest.raises(ConfigInputChanged, match="link changed during capture"):
                render(edit_mask, declaration_edit=(path, original, proposed))
            assert _tree(case.root) == before
            return
    elif other_edit == "overlay_mode":
        (case.root / "library/skills/stage-skill/scripts/run.sh").chmod(0o700)
    elif other_edit == "unit":
        compose_host_timers = composer.compose_host_timers

        def changed_unit(*args, **kwargs):
            directory = compose_host_timers(*args, **kwargs)
            service = next(directory.glob("*.service"))
            service.write_bytes(service.read_bytes() + b"\n# Changed job definition\n")
            return directory

        monkeypatch.setattr(composer, "compose_host_timers", changed_unit)
    candidate = render(edit_mask, declaration_edit=(path, original, proposed))
    snapshot = snapshot_from_plan(candidate, installation, revision)
    instructions = candidate.content(_changes(candidate)[case.paths.bot_runtime("engineer") / "CLAUDE.md"])
    intent = {"fleet": "primary", "snapshot": current["fingerprint"], "source": _digest(original),
              "mission": mission, "proposed": _digest(proposed), "instructions": _digest(instructions)}
    if other_edit in {"overlay", "overlay_mode"}:
        with pytest.raises(UpdateError, match="other generated settings changed"):
            check_candidate(current, snapshot, candidate, intent)
    elif other_edit == "unit":
        with pytest.raises(UpdateError, match="other team configuration changed"):
            check_candidate(current, snapshot, candidate, intent)
    else:
        check_candidate(current, snapshot, candidate, intent)
        for directory in (case.paths.runtime_fleet / "timers", case.root / "runtime/_host/timers"):
            assert _changes(candidate)[directory].after == _changes(baseline)[directory].after
    assert path.read_bytes() == original
    assert live.read_bytes() == installed
    assert mission.encode() in instructions
    assert snapshot["fleets"]["primary"]["fleet"].encode() == proposed
    assert str(path) not in {row["target"] for row in snapshot["owned_outputs"]}
    conf = _changes(candidate)[case.paths.bot_runtime("engineer") / "bot.conf"]
    assert conf.after == _changes(baseline)[case.paths.bot_runtime("engineer") / "bot.conf"].after
    assert json.loads(candidate.content(_changes(candidate)[case.paths.runtime / "composed.json"]))[
        "files"]["fleet.yaml"]["sha256"] == _digest(proposed)
    _write(case.root / "library/expertise/stage-role.md", "# Local edit\nUnpublished engineer instruction.\n")
    with pytest.raises(MissionError, match="unpublished instruction changes"):
        preview_mission(case.package, "primary", mission)


@pytest.mark.parametrize("drift", ["changed", "removed", "unreadable"])
def test_mission_render_releases_only_confirmed_declaration_drift(staging_case, monkeypatch, drift):
    from types import SimpleNamespace

    from claudlobby import mission_edit, update_entry
    from claudlobby.git_update import MissionConflict

    case = staging_case
    path = case.paths.fleet_yaml
    starting_bytes = path.read_bytes()
    replacement = starting_bytes + b"# approved change\n"
    if drift == "changed":
        path.write_bytes(starting_bytes + b"# concurrent local save\n")
    elif drift == "removed":
        path.unlink()
    else:
        read_bytes = Path.read_bytes

        def read(source):
            if source == path:
                raise PermissionError("the saved declaration cannot be read")
            return read_bytes(source)

        monkeypatch.setattr(Path, "read_bytes", read)

    # Change the source in the interval after reviewed_declaration returned
    # its verified bytes but before the renderer takes its own snapshot.
    monkeypatch.setattr(mission_edit, "reviewed_declaration", lambda *args: (path, starting_bytes, replacement))
    monkeypatch.setattr(update_entry, "_render_paths", lambda *args: [case.paths])
    record = {"mission_edit": {"fleet": "primary"}, "target": case.package.source_revision, "phase": "prepare",
              "finalized": False, "maintenance": False, "git_complete": False}
    store = SimpleNamespace(root=case.root)
    expected = PlanError if drift == "unreadable" else MissionConflict
    with pytest.raises(expected) as error:
        update_entry._render_candidate(store, record, case.package)
    if drift == "unreadable":
        assert isinstance(error.value.__cause__, PermissionError)
    assert not (case.root / "state/update-work/render").exists()


@pytest.mark.parametrize("edit", [False, True])
def test_a_render_records_what_the_check_warned_about_but_for_a_reviewed_edit(staging_case, monkeypatch, edit):
    """A mission edit has a person waiting for it alone, so it keeps quiet and leaves no list."""
    from claudlobby import mission_edit, update_entry

    case, render = staging_case, config_staging.render_git_configuration
    body = yaml.safe_load(case.paths.fleet_yaml.read_text())
    body["fleet"]["bots"]["primary-worker"]["telegram"] = {"token_env": "TELEGRAM_TOKEN_PRIMARY"}
    case.paths.fleet_yaml.write_text(yaml.safe_dump(body, sort_keys=False))
    # An edit is compared with the committed configuration, which this case has not: only the check is asked here.
    monkeypatch.setattr(mission_edit, "reviewed_declaration", lambda *args: None)
    monkeypatch.setattr(config_staging, "render_git_configuration",
                        lambda paths, declaration_edit=None, **options: render(paths, **options))
    monkeypatch.setattr(update_entry, "_render_paths", lambda *args: [case.paths])
    saved = []
    record = {"target": case.package.source_revision, **({"mission_edit": {"fleet": "primary"}} if edit else {})}
    update_entry._render_candidate(SimpleNamespace(root=case.root, installation=case.package.installation,
                                                   save=lambda kept: saved.append(json.dumps(kept))), record, case.package)
    [kept] = map(json.loads, saved)
    assert kept["candidate_render"]
    if edit:
        assert "render_warnings" not in kept
        return
    [row] = [row for row in kept["render_warnings"] if row["key"] == "TELEGRAM_TOKEN_PRIMARY"]
    assert row == {"category": "env-unset", "meaning": "a required var resolves to no value at any .env tier",
                   "team": "primary", "bots": ["primary-worker"], "key": "TELEGRAM_TOKEN_PRIMARY"}


#: A made-up key beside the switches: it may appear in no file, record, line or error of an update.
FAKE_KEY = "made-up-key-5e1f0c"


def _env(path, *switches):
    """One `.env` level: the switches given, each "NAME=VALUE", beside the made-up key."""
    return _write(path, "".join(f"export {line}\n" for line in (*switches, f"EXAMPLE_API_KEY={FAKE_KEY}")))


def _render(case, *teams, again=False):
    if again:
        shutil.rmtree(case.root / "state/update-work/render")
    return config_staging.render_git_configuration([case.paths, *teams], revision=case.package.source_revision)


def _carried(plan, trees, confs=()):
    """The shipped switches that these units and bot.conf files hand a process, whatever names them."""
    changes = _changes(plan)
    texts = [text.decode() for tree in trees for text in _files(plan, changes[tree]).values()]
    texts += [plan.content(changes[conf]).decode() for conf in confs]
    found = {}
    for name in switches.env_names():
        for text in texts:
            for value in re.findall(rf"\b{name}(?:=[\"']?|</key>\s*<string>)([^\s\"'<]*)", text):
                assert found.setdefault(name, value) == value
    return found


def _switches_asked_for(monkeypatch):
    """{renderer: every flag it asks its cascade for}, of a bot's files, a team's timers and the computer's."""
    asked, at_work, resolves_to = {}, [], env_tiers.resolves_to

    def watched(name, render):
        def rendering(*args, **kwargs):
            at_work.append(asked.setdefault(name, set()))
            try:
                return render(*args, **kwargs)
            finally:
                at_work.pop()
        return rendering

    def asks(cascade, flag, value):
        if at_work:
            at_work[-1].add(flag)
        return resolves_to(cascade, flag, value)
    monkeypatch.setattr(env_tiers, "resolves_to", asks)
    for name in ("render_bot_files", "compose_fleet_timers", "compose_host_timers"):
        monkeypatch.setattr(composer, name, watched(name, getattr(composer, name)))
    return asked


def test_a_plan_lists_no_env_file_and_nothing_of_one_but_its_switches(staging_case):
    """Every level holds a key; none of the files, names, values or digests is in anything the render keeps."""
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    levels = [_env(Path.home() / ".env", "PLANE_EMIT_DISABLED=0"),
              _env(case.root / ".env", "PLANE_PRUNE_ENABLED=1", "PLANE_EXPIRE_ENABLED=off", "TASK_RECHECK_ENABLED="),
              _env(team.fleet_dir / ".env", "SESSION_EXPORT_ENABLED=0"),
              _env(team.bot_runtime("secondary-worker") / ".env", "PLANE_EMIT_DISABLED=1")]
    plan = _render(case, team)
    assert plan.effects["switches"] == {
        "host": {"PLANE_PRUNE_ENABLED": "1"},
        "fleets": {"primary": {"PLANE_EMIT_DISABLED": "0"},
                   "secondary": {"PLANE_EMIT_DISABLED": "0", "SESSION_EXPORT_ENABLED": "0"}}}
    assert not [path for path in plan.inputs if Path(path).name == ".env"]
    kept = b"".join(path.read_bytes() for path in sorted(plan.directory.rglob("*")) if path.is_file())
    for level in levels:
        assert hashlib.sha256(level.read_bytes()).hexdigest().encode() not in kept
    assert FAKE_KEY.encode() not in kept and b"EXAMPLE_API_KEY" not in kept
    assert b"TASK_RECHECK_ENABLED" not in (plan.directory / "render.json").read_bytes()


@pytest.mark.parametrize("value", ["0", "1"])
def test_the_recorded_switches_are_the_ones_the_units_and_bot_files_carry(staging_case, monkeypatch, value):
    """Every switch the registry knows is set at every level. What the output carries is what is recorded, and
    no renderer asks for one that its scope of the table lacks: it would never be handed that one."""
    case = staging_case
    asked = _switches_asked_for(monkeypatch)
    other = {"0": "1", "1": "0"}[value]
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    _env(case.root / ".env", *(f"{name}={value}" for name in switches.env_names()))
    _env(team.fleet_dir / ".env", *(f"{name}={other}" for name in switches.env_names()))
    plan = _render(case, team)
    recorded = plan.effects["switches"]
    assert recorded["host"] == dict.fromkeys(composer.ENV_SWITCHES["host"], value)
    assert recorded["fleets"] == {"primary": dict.fromkeys(composer.ENV_SWITCHES["fleet"], value),
                                  "secondary": dict.fromkeys(composer.ENV_SWITCHES["fleet"], other)}
    assert _carried(plan, [case.root / "runtime/_host/timers"]) == recorded["host"]
    for name, paths in (("primary", case.paths), ("secondary", team)):
        expected = dict(recorded["fleets"][name])
        if expected["PLANE_EMIT_ENABLED"] == "0":
            del expected["PLANE_EMIT_ENABLED"]  # read by the first team's registry scan; no unit is told a 0
        assert _carried(plan, [paths.runtime_fleet / "timers"],
                        [paths.bot_runtime(f"{name}-{bot}") / "bot.conf" for bot in ("manager", "worker")]) == expected
    for renderer, scope in (("render_bot_files", "fleet"), ("compose_fleet_timers", "fleet"),
                            ("compose_host_timers", "host")):
        assert asked[renderer] and asked[renderer] <= set(composer.ENV_SWITCHES[scope]), renderer


def test_each_scope_is_resolved_once_for_all_that_renders_from_it(staging_case, monkeypatch):
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    asked, real = [], env_tiers.cascade
    monkeypatch.setattr(env_tiers, "cascade", lambda tiers: asked.append(1) or real(tiers))
    monkeypatch.setattr(config_staging, "validate", lambda *_args, **_kwargs: SimpleNamespace(
        has_errors=False, categorized=lambda: ()))  # it reads the levels for its own warnings
    _render(case, team)
    assert len(asked) == 3  # the computer and two teams


EXAMPLE_TEAMS = sorted((Path(__file__).resolve().parents[1] / "examples/teams").glob("*/fleet.yaml"))


@pytest.fixture
def script_starts(staging_case, monkeypatch):
    """The runtime itself says where the levels are. One entry for each time its script was started: the bot folder and team."""
    monkeypatch.setattr(env_tiers, "read_tiers", read_tiers)
    starts, run = [], subprocess.run

    def watched(argv, *args, **kwargs):
        if str(argv[1:2]).find("env-tiers.sh") > 0:
            starts.append(tuple(argv[2:]))
        return run(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", watched)
    return starts


@pytest.mark.parametrize("example", EXAMPLE_TEAMS, ids=lambda path: path.parent.name)
def test_every_example_team_comes_out_the_same_with_the_script_asked_once(staging_case, script_starts, monkeypatch, example):
    case, name = staging_case, yaml.safe_load(example.read_bytes())["fleet"]["name"]
    folder = case.root / "local" / name
    _write(folder / "fleet.yaml", example.read_text(encoding="utf-8"))
    _env(case.root / ".env", "PLANE_PRUNE_ENABLED=1")
    _env(folder / ".env", "SESSION_EXPORT_ENABLED=0")
    team = Paths(root=case.root, fleet_dir=folder, package=case.package)
    noon = datetime.datetime(2026, 12, 29, 12, tzinfo=datetime.timezone.utc)  # a render writes down when it was
    monkeypatch.setattr(composer, "datetime", SimpleNamespace(timezone=datetime.timezone, datetime=SimpleNamespace(now=lambda _zone: noon)))
    kept = _tree(_render(case, team).directory)
    asked = list(script_starts)
    script_starts.clear()
    monkeypatch.setattr(config_staging, "_render_configuration", config_staging._render_configuration.__wrapped__)
    assert _tree(_render(case, team, again=True).directory) == kept
    assert len(asked) == len(set(asked)) and set(asked) == set(script_starts) and len(script_starts) > len(asked)


def test_a_render_starts_the_script_once_for_each_question(staging_case, script_starts):
    """Of a team of three bots: each bot, the team and the computer. The check and the composer ask the same."""
    case = staging_case
    text = case.paths.fleet_yaml.read_text(encoding="utf-8")
    _write(case.paths.fleet_yaml, text + "    primary-third:\n      expertise: [stage-role]\n")
    _render(case)
    assert len(script_starts) == 5 and len(set(script_starts)) == 5


def test_a_bots_env_that_appears_during_a_render_is_seen(staging_case, script_starts, monkeypatch):
    case, seen = staging_case, []
    file = case.paths.bot_runtime("primary-worker") / ".env"

    def asked(paths, bot_name=None, *args, **kwargs):
        rows = read_tiers(paths, bot_name, *args, **kwargs)
        if bot_name == "primary-worker":
            seen.append(rows[-1].state)
            _env(file)
        return rows
    monkeypatch.setattr(env_tiers, "read_tiers", asked)
    _render(case)
    assert seen == ["absent", "present"]
    assert sum(bot == str(file.parent) for bot, _ in script_starts) == 1


def test_each_render_asks_for_itself_also_after_one_that_failed(staging_case, script_starts, monkeypatch, tmp_path):
    """The comparison after a yes stands on two answers, never on one that was kept."""
    case, native = staging_case, tmp_path / "native"
    shutil.copytree(case.package.native, native)
    case.package = replace(case.package, native=native)
    case.paths = Paths(root=case.root, package=case.package)
    _env(case.root / ".env", "SESSION_EXPORT_ENABLED=0")
    assert _render(case).effects["switches"]["fleets"]["primary"]["SESSION_EXPORT_ENABLED"] == "0"
    elsewhere = _env(tmp_path / "elsewhere/.env", "SESSION_EXPORT_ENABLED=1")
    _write(native / "env-tiers.sh", f"printf 'root\\t%s\\tpresent\\n' '{elsewhere}'\n")
    with monkeypatch.context() as broken:
        broken.setattr(config_staging, "validate", lambda *_args, **_kwargs: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            _render(case, again=True)
    _write(native / "env-tiers.sh", f"printf 'root\\t%s\\tabsent\\n' '{tmp_path / 'nothing'}'\n")
    assert _render(case).effects["switches"]["fleets"]["primary"] == {}


def test_a_key_or_a_level_file_that_changes_after_the_render_is_no_input(staging_case):
    """Nor to the check of an updater from before the switches were recorded, which compares every input. One whole
    update has them change before its first stop: tests/test_update_operation.py, `test_an_env_file_that_changes...`."""
    case = staging_case
    level = _env(case.root / ".env", "PLANE_EMIT_DISABLED=1")
    bot = case.paths.bot_runtime("primary-worker")
    bot.mkdir(parents=True)
    plan = _render(case)

    def check():
        plan.check_fresh()
        for path, recorded in plan.inputs.items():  # the older check_inputs, as it was
            assert path_state(Path(path), source=recorded["follow_links"]) == recorded["state"], path

    for text in ("export PLANE_EMIT_DISABLED=1\nexport EXAMPLE_API_KEY=another-made-up-key\n",  # a key replaced
                 f"export PLANE_EMIT_DISABLED=1\nexport EXAMPLE_API_KEY={FAKE_KEY}\nexport ANOTHER_KEY=made-up\n",  # saved
                 "export PLANE_EMIT_DISABLED=1\n",  # removed
                 "export PLANE_EMIT_DISABLED=0\n"):  # a switch
        _write(level, text)
        check()
    for path in (Path.home() / ".env", bot / ".env"):  # levels that were not there
        _env(path)
        check()
    level.chmod(0)
    check()
    level.unlink()
    check()
    _write(case.root / "library/expertise/stage-role.md", "# Stage role\nChanged.\n")
    with pytest.raises(ConfigInputChanged, match="stage-role|library"):
        plan.check_fresh()


def test_the_file_the_finder_leaves_in_an_opened_folder_is_no_change(staging_case):
    case = staging_case
    left = [case.root / "library" / place / ".DS_Store" for place in ("", "skills", "skills/stage-skill")]
    for path in (left[0], left[2]):
        path.write_text("the window as it was")
    plan = _render(case)
    copied = _files(plan, _changes(plan)[case.paths.bot_runtime("primary-worker") / ".claude/skills"])
    assert "stage-skill/SKILL.md" in copied and not [name for name in copied if ".DS_Store" in name]
    for path in left:
        path.write_text("another window")
    plan.check_fresh()
    left[0].unlink()  # A cleaner takes it away again.
    plan.check_fresh()
    left[0].symlink_to(case.root / "fleet.yaml")
    with pytest.raises(ConfigInputChanged, match="input changed"):
        plan.check_fresh()
    left[0].unlink()
    left[0].mkdir()
    with pytest.raises(ConfigInputChanged, match="input changed"):
        plan.check_fresh()
    left[0].rmdir()
    left[0].with_name(".DS_Store2").write_text("another name")
    with pytest.raises(ConfigInputChanged, match="input changed"):
        plan.check_fresh()


def test_two_renders_are_compared_without_that_file_too(tmp_path, monkeypatch):
    """A new team's start and a change of a team's projects each compare what two renders read."""
    from claudlobby import projects_edit, published_state
    monkeypatch.setattr(published_state, "_moved_switches", lambda _before: set())
    source, candidate = tmp_path / "source", tmp_path / "candidate"
    for folder in (source, candidate):
        _write(folder / "library/note.md", "A note.")

    def read(folder):
        library = folder / "library"
        return SimpleNamespace(inputs={str(library): {"follow_links": True, "state": path_state(library, source=True)}})
    before, theirs = read(source), read(candidate)
    _write(source / "library/.DS_Store", "a window")
    now = read(source)
    published_state.require_same_inputs(before, now, {})
    assert projects_edit._same_inputs(now, before, source, candidate)
    assert projects_edit._same_inputs(now, theirs, source, candidate)
    _write(source / "library/note.md", "Another note.")
    with pytest.raises(published_state.ChangesNotLive):
        published_state.require_same_inputs(before, read(source), {})
    assert not projects_edit._same_inputs(read(source), before, source, candidate)
    assert not projects_edit._same_inputs(read(source), theirs, source, candidate)


def test_a_plan_from_before_the_switches_were_recorded_passes_over_its_env_files_alone(staging_case):
    case = staging_case
    level = _env(case.root / ".env", "PLANE_EMIT_DISABLED=1")
    plan = _render(case)
    effects = {key: value for key, value in plan.effects.items() if key != "switches"}
    older = replace(plan, effects=effects,
                    inputs={**plan.inputs, str(level): {"follow_links": True, "state": path_state(level, source=True)}})
    level.unlink()
    older.check_fresh()
    assert config_staging.changed_switches(older, case.package) == []
    with pytest.raises(ConfigInputChanged, match="input changed"):
        replace(older, effects=plan.effects).check_fresh()  # a plan that records its switches lists no such file
    _write(case.root / "library/expertise/stage-role.md", "# Stage role\nChanged.\n")
    with pytest.raises(ConfigInputChanged, match="input changed"):
        older.check_fresh()


def test_a_changed_switch_is_named_with_its_scope_and_file_and_nothing_else_of_it(staging_case):
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    root, own = case.root / ".env", team.fleet_dir / ".env"
    _env(root, "PLANE_PRUNE_ENABLED=1")
    _env(own, "SESSION_EXPORT_ENABLED=1", "TASK_RECHECK_ENABLED=0")
    plan = _render(case, team)

    def changed():
        rows = config_staging.changed_switches(plan, case.package)
        assert FAKE_KEY not in json.dumps(rows) and "EXAMPLE_API_KEY" not in json.dumps(rows)
        return [(row["team"], row["switch"], row["was"], row["now"], row["file"]) for row in rows]

    assert changed() == []
    _env(root, "PLANE_PRUNE_ENABLED=1", "UNRELATED_ENABLED=1")
    assert changed() == []
    _env(root, "PLANE_EXPIRE_ENABLED=0")
    _env(own, "SESSION_EXPORT_ENABLED=0", "TASK_RECHECK_ENABLED=later")
    assert changed() == [(None, "PLANE_EXPIRE_ENABLED", None, "0", str(root)),
                         (None, "PLANE_PRUNE_ENABLED", "1", None, None),
                         ("secondary", "SESSION_EXPORT_ENABLED", "1", "0", str(own)),
                         ("secondary", "TASK_RECHECK_ENABLED", "0", None, str(own))]


def test_status_names_a_changed_switch_and_its_file_and_nothing_else_of_that_file(staging_case, monkeypatch):
    """The words a person reads, around the comparison itself. A whole update has them in
    tests/test_update_operation.py, `test_a_switch_changed_while_the_team_is_stopped...`."""
    from claudlobby import git_update as updater
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    root, level = _env(case.root / ".env"), _env(team.fleet_dir / ".env", "TASK_RECHECK_ENABLED=1")
    plan = _render(case, team)

    def answers(command, **_options):  # what the checkout that rendered it prints
        return subprocess.CompletedProcess(command, 0, json.dumps(config_staging.changed_switches(plan, case.package)), "")
    monkeypatch.setattr(updater, "_application_environment", lambda *_args: {})
    monkeypatch.setattr(updater.subprocess, "run", answers)

    def said():
        record = {"phase": "done", "git_complete": True, "config_fingerprint": plan.fingerprint}
        view = updater._switches_now(case.package.installation, record, {})
        for hidden in (FAKE_KEY, "EXAMPLE_API_KEY", "OTHER_TOKEN", "OTHER_ENABLED", "a note"):
            assert hidden not in json.dumps(view)
        return view.get("switches", {}).get("message")
    assert said() is None
    _env(root, "PLANE_PRUNE_ENABLED=1", "OTHER_ENABLED=1")
    _write(level, f"# a note\nexport OTHER_TOKEN='{FAKE_KEY}'\nexport TASK_RECHECK_ENABLED=\n")
    assert said() == (f"PLANE_PRUNE_ENABLED for this computer was not set and is now 1 in {root}; TASK_RECHECK_ENABLED "
                      f"for team secondary was 1 and is no longer 0 or 1 in {level}. This configuration keeps what it "
                      "was approved with. The next update uses the change.")
    root.unlink()
    level.unlink()
    assert said().startswith("TASK_RECHECK_ENABLED for team secondary was 1 and no .env file sets it now.")


def test_the_computers_switches_are_compared_through_the_team_they_were_rendered_through(staging_case):
    """Its units read the first team's levels, by the path of its file; a second team's never reach them."""
    case = staging_case
    # Before the team at the root by its name and in the list, after it by its file.
    other = _fleet(case.root, case.root / "local/alpha", "alpha", case.package)
    _env(case.root / ".env", "PLANE_EXPIRE_ENABLED=1")
    _env(other.fleet_dir / ".env", "PLANE_EXPIRE_ENABLED=0")
    plan = config_staging.render_git_configuration([other, case.paths], revision=case.package.source_revision)
    assert plan.effects["switches"]["host"] == {"PLANE_EXPIRE_ENABLED": "1"}
    assert config_staging.changed_switches(plan, case.package) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
@pytest.mark.parametrize("level", ["host", "root", "fleet", "bot"])
def test_a_level_that_cannot_be_opened_is_named_by_the_render_and_the_comparison(staging_case, level):
    """No bot could start with it. Both say so of every file a start reads, so a render that is made again
    because of one always stops at it, and before the comparison says that another is not text."""
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    path = {"host": Path.home() / ".env", "root": case.root / ".env", "fleet": team.fleet_dir / ".env",
            "bot": team.bot_runtime("secondary-worker") / ".env"}[level]
    _env(path)
    plan = _render(case, team)
    path.chmod(0)
    said = (f"{path} cannot be opened (Permission denied), and a bot that reads it cannot start until it can: "
            "make it readable again")
    with pytest.raises(LevelUnopened, match=f"^{re.escape(said)}$"):
        _render(case, team, again=True)
    (Path.home() if level == "root" else case.root).joinpath(".env").write_bytes(b"\xff\n")
    with pytest.raises(LevelUnopened, match=f"^{re.escape(said)}$"):
        config_staging.changed_switches(plan, case.package)


@pytest.mark.skipif(os.geteuid() == 0, reason="root enters any folder")
@pytest.mark.parametrize("whose", ["team", "bot"])
def test_a_folder_that_cannot_be_entered_stops_an_update_before_its_approval(staging_case, whose):
    """A `.env` in it looks like one that is not there, to the runtime's own listing too. But such a folder holds more
    that a render reads: the render refuses, and so does the check of its inputs, if the folder was shut after it."""
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    folder = {"team": team.fleet_dir, "bot": team.bot_runtime("secondary-worker")}[whose]
    level = _env(folder / ".env", "SESSION_EXPORT_ENABLED=1")
    plan = _render(case, team)
    folder.chmod(0)
    try:
        assert not os.path.isfile(level)
        for looks in (plan.check_inputs, lambda: _render(case, team, again=True)):
            with pytest.raises((PlanError, PermissionError), match=re.escape(f"Permission denied: '{folder}")):
                looks()
    finally:
        folder.chmod(0o755)


def test_a_level_that_is_not_text_is_never_compared_as_one_that_sets_nothing(staging_case):
    case = staging_case
    level = _env(case.root / ".env", "PLANE_PRUNE_ENABLED=1")
    plan = _render(case)
    level.write_bytes(level.read_bytes() + b"\xff\n")
    with pytest.raises(UnicodeDecodeError, match=f"^{re.escape(str(level))} is not text \\(line 3\\)$"):
        config_staging.changed_switches(plan, case.package)


@pytest.mark.parametrize("level", ["host", "root", "fleet", "bot"])
def test_a_level_that_is_not_text_stops_no_render_at_any_level(staging_case, level):
    """A shell reads such a file, so a bot can start with it. A team's own and a bot's own are named: the
    first team's own is the data root's."""
    case = staging_case
    team = _fleet(case.root, case.root / "local/secondary", "secondary", case.package)
    path = {"host": Path.home() / ".env", "root": case.root / ".env", "fleet": team.fleet_dir / ".env",
            "bot": team.bot_runtime("secondary-worker") / ".env"}[level]
    path.unlink(missing_ok=True)
    before = _render(case, team)
    _env(path).write_bytes(path.read_bytes() + b"\xff\n")
    said = []
    shutil.rmtree(case.root / "state/update-work/render")
    after = config_staging.render_git_configuration([case.paths, team], revision=case.package.source_revision,
                                                    log=said.append)
    assert after.effects == before.effects
    named = [f"{path} is not text (line 2): its settings are not checked"]
    assert [line for line in said if "not text" in line] == ([] if level == "host" else named)


def test_levels_that_cannot_be_looked_up_are_neither_rendered_nor_compared(staging_case, monkeypatch):
    """An update stops there with every bot still up, rather than switch off what a person switched on."""
    case = staging_case
    _env(case.root / ".env", "PLANE_PRUNE_ENABLED=1")
    plan = _render(case)

    def unavailable(*_args, **_kwargs):
        raise env_tiers.ResolverUnavailable("no resolver")
    monkeypatch.setattr(env_tiers, "read_tiers", unavailable)
    with pytest.raises(env_tiers.ResolverUnavailable, match="no resolver"):
        config_staging.changed_switches(plan, case.package)
    with pytest.raises(env_tiers.ResolverUnavailable, match="no resolver"):
        _render(case, again=True)
    assert not list((case.root / "state/update-work").rglob("render.json"))
