"""Compare rendered artifacts in a disposable installation, with activation held."""

from dataclasses import replace
import shutil

import pytest

from claudlobby import composer, config, config_staging
from claudlobby.active_config import _fingerprint, snapshot_from_plan
from claudlobby.config_evidence import _compare_staged_policy
from claudlobby.config_plan import ConfigPlanBuilder
from claudlobby.context import Context
from tests.test_codex_config import _attach, _edit
from tests.test_fleet_equipment import equipped, staging_case  # noqa: F401


def _private_plan(paths):
    fleet, defaults = config.load_fleet(paths.fleet_yaml)
    builder = ConfigPlanBuilder(paths.root, (fleet.name,), effects={"bot_paths": {}, "units": []})
    digest = builder.input_content(paths.fleet_yaml)
    builder.effects.update(fleet_manifests={fleet.name: str(paths.fleet_yaml)}, fleet_sources={fleet.name: {
        "fleet": {"path": str(paths.fleet_yaml), "sha256": digest},
        "projects": {"path": str(paths.projects_yaml), "sha256": builder.input_content(paths.projects_yaml)}}})
    for bot in fleet.bots.values():
        config_staging._bot(builder, Context(paths, fleet, defaults), bot,
            composer.bot_boot_delay_s(bot, fleet, paths), {}, None,
            committed_trees={}, preview=True)
    return builder.freeze(paths.package.source_revision)


@pytest.fixture
def mixed(equipped):  # noqa: F811
    _attach(equipped)
    _edit(equipped, lambda f: f["bots"]["primary-manager"].update(agent_cli="claude", model="sonnet"))
    paths = equipped.paths
    plan = _private_plan(paths)
    current = snapshot_from_plan(plan, paths.package.installation, plan.revision)
    shutil.rmtree(plan.directory)
    return equipped, current


def _compare(current, plan, installation):
    return _compare_staged_policy(current, plan, installation=installation,
        current_fingerprint=current["fingerprint"], render_fingerprint=plan.fingerprint)


@pytest.mark.parametrize("edit,instructions,settings", [
    ("unchanged", "same", "same"),
    ("voice", "changed", "same"),
    ("withdraw", "same", "changed"),
    ("command", "same", "changed"),
    ("hook", "same", "changed"),
    ("provider", "unknown", "unknown"),
])
def test_mixed_policy_uses_the_original_provider_for_each_bot(mixed, edit, instructions, settings):
    case, current = mixed
    if edit == "voice":
        voice = case.root / "library/voices/precise.md"
        voice.write_text(voice.read_text().replace("each fact", "both inputs"))
    elif edit == "withdraw":
        _edit(case, lambda f: f["bots"]["primary-worker"].update(tool_permissions={}))
    elif edit == "command":
        _edit(case, lambda f: f["bots"]["primary-worker"]["tool_permissions"].setdefault("deny", []).append(
            "Bash(claudlobby --json assignment complete *)"))
    elif edit == "hook":
        hook = case.paths.fleet_state / "codex/primary-worker/hooks.json"
        row = next(item for item in current["owned_outputs"] if item["target"] == str(hook))
        row["state"]["mode"] ^= 0o100
        current["fingerprint"] = _fingerprint(current)
    elif edit == "provider":
        _edit(case, lambda f: f["bots"]["primary-manager"].update(agent_cli="codex", model="sample-model"))
    paths = replace(case.paths, package=replace(case.package, source_revision="b" * 40))
    plan = _private_plan(paths)
    assert _compare(current, plan, paths.package.installation) == {
        "instructions": instructions, "settings": settings}


def test_missing_receipt_hook_or_unreadable_toml_gives_no_assurance(mixed):
    case, current = mixed
    plan = _private_plan(case.paths)
    worker = case.paths.bot_runtime("primary-worker")
    hook = case.paths.fleet_state / "codex/primary-worker/hooks.json"
    outputs = current["owned_outputs"]
    unknown = {"instructions": "unknown", "settings": "unknown"}
    for target in (worker / "AGENTS.md", worker / ".codex/config.toml", worker / ".codex/rules/claudlobby.rules", hook):
        rows = [item for item in outputs if item["target"] != str(target)]
        assert len(rows) + 1 == len(outputs)
        bad = dict(current, owned_outputs=rows)
        bad["fingerprint"] = _fingerprint(bad)
        assert _compare(bad, plan, case.package.installation) == unknown
    toml = next(row for row in plan.changes if row.target == str(worker / ".codex/config.toml"))
    (plan.directory / "files" / toml.after["sha256"]).write_bytes(b"changed after preparation")
    assert _compare(current, plan, case.package.installation) == unknown


@pytest.mark.parametrize("overlay", [False, True])
def test_current_diff_keeps_the_selected_bots_external_hook(equipped, monkeypatch, overlay):  # noqa: F811
    import os
    from types import SimpleNamespace

    from claudlobby import active_config
    from claudlobby.standalone import resources
    from claudlobby.commands import releases
    from tests.test_fleet_equipment import _manifest

    case = equipped
    _manifest(case, default="codex")
    _edit(case, lambda f: f["defaults"].update(model="sample-model", effort="high"))
    if overlay:
        directory = case.root / "local/primary"
        directory.mkdir(parents=True)
        for entry in ("fleet.yaml", "library"):
            (case.root / entry).rename(directory / entry)
        case.paths = replace(case.paths, fleet_dir=directory)
    plan = _private_plan(case.paths)
    snapshot = snapshot_from_plan(plan, case.package.installation, plan.revision)
    active_config.publish_current_config(snapshot, installation=case.package.installation, expected_previous=None)
    monkeypatch.setattr(resources, "get_resources", lambda: case.package)
    monkeypatch.setattr(active_config, "runtime_read_stamp", lambda *_a, **_k:
                        SimpleNamespace(check=lambda *_a, **_k: None))
    worker = case.paths.bot_runtime("primary-worker")
    home = case.paths.fleet_state / "codex/primary-worker"
    other = home.parent / "primary-manager/hooks.json"
    hook = home / "hooks.json"
    home.mkdir(parents=True, mode=0o700)
    (home / "config.toml").write_text("# private native state")
    hook.write_text("changed hook")

    def changed(bot):
        args = SimpleNamespace(root=case.root, fleet="primary", bot=bot, seed=False,
                               public_command="config.diff", fingerprint=None)
        data = releases.dispatch(args).data
        assert "private native state" not in str(data) and "changed hook" not in str(data)
        return {row["path"]: row["change"] for row in data["changes"]}

    # Unpublished manifest changes must never select a different runtime.
    _manifest(case, default="claude")
    selected = changed("primary-worker")
    assert selected[str(hook)] == "content" and str(other) not in selected
    assert str(worker / ".codex/rules/claudlobby.rules") in selected
    assert str(worker / "AGENTS.md") in selected and str(worker / ".codex/config.toml") in selected
    assert str(home / "config.toml") not in selected
    assert str(hook) not in changed("primary-manager")
    whole = changed(None)
    assert set(selected) <= set(whole) and str(other) in whole
    entry = next(row for row in plan.changes if row.target == str(hook))
    hook.write_bytes(plan.content(entry))
    hook.chmod(0o600)
    assert changed("primary-worker")[str(hook)] == "unchanged"
    hook.chmod(0o644)
    assert changed("primary-worker")[str(hook)] == "mode"
    hook.unlink()
    assert changed("primary-worker")[str(hook)] == "content"
    hook.mkdir()
    os.mkfifo(hook / "unmanaged")
    assert changed("primary-worker")[str(hook)] == "content"
    shutil.rmtree(plan.directory)
