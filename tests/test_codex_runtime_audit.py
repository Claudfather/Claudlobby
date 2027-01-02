"""The operator's runtime audit uses the same provider files as composition."""
from __future__ import annotations

import json

import pytest

from claudlobby import config, config_staging, freshbox
from tests.test_fleet_equipment import _manifest, _tree, equipped, staging_case  # noqa: F401


@pytest.fixture
def published(equipped):  # noqa: F811
    case = equipped
    _manifest(case, worker="codex")
    files = config_staging.render_native_files(case.paths)["primary-worker"]
    (case.paths.fleet_state / "codex/primary-worker").mkdir(parents=True, mode=0o700)
    for target, (body, mode) in files.files.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        target.chmod(mode)
    # Git publication creates the managed tree directories at 0755,
    # independently of this test process's umask.
    root = case.paths.bot_runtime("primary-worker")
    for tree in (root / ".agents/skills", root / "tools"):
        tree.chmod(0o755)
        for child in tree.rglob("*"):
            if child.is_dir():
                child.chmod(0o755)
    fleet, _ = config.load_fleet(case.paths.fleet_yaml)
    return case, fleet, fleet.bots["primary-worker"]


def _audit(published):
    case, fleet, bot = published
    before = _tree(case.root)
    findings = freshbox.audit_bot(bot, fleet, case.paths)
    assert before == _tree(case.root)
    return {f.kind for f in findings if f.severity == freshbox.FAIL}


def test_runtime_audit_never_infers_codex_approval_from_a_claude_policy(published, monkeypatch):
    case, fleet, worker = published
    root = case.paths.bot_runtime(worker.bot_id)
    (root / ".claude").mkdir()
    (root / ".claude/settings.local.json").write_text("unrelated")
    original = freshbox.compose_settings_local
    calls = []

    def record(bot, *args, **kwargs):
        calls.append(bot.bot_id)
        return original(bot, *args, **kwargs)

    monkeypatch.setattr(freshbox, "compose_settings_local", record)
    assert _audit(published) == {"native_runtime_unqualified"}
    assert not calls
    freshbox.audit_bot(fleet.bots["primary-manager"], fleet, case.paths)
    assert calls == ["primary-manager"]


@pytest.mark.parametrize("relative,kind", [
    ("AGENTS.md", "native_instructions"),
    (".codex/config.toml", "native_settings"),
    (".codex/rules/claudlobby.rules", "native_settings"),
    (".agents/skills/stage-skill/data/sample.bin", "native_skills"),
    ("tools/stage-tool.sh", "native_tools"),
    ("hooks.json", "native_hooks"),
])
def test_runtime_audit_reports_changed_files_without_exposing_contents(published, relative, kind):
    from claudlobby.commands.config_validation import _safe_finding

    case, fleet, bot = published
    root = case.paths.bot_runtime(bot.bot_id)
    home = case.paths.fleet_state / "codex" / bot.bot_id
    target = (home if relative == "hooks.json" else root) / relative
    target.write_text("private changed value")
    rows = [_safe_finding(f) for f in freshbox.audit_bot(bot, fleet, case.paths) if f.kind == kind]
    assert len(rows) == 1 and rows[0]["severity"] == "fail" and rows[0]["remedy"]
    assert "private changed value" not in json.dumps(rows)
    assert str(home) not in json.dumps(rows)


def test_runtime_audit_catches_mode_removal_stale_skills_and_override(published):
    case, _, bot = published
    root = case.paths.bot_runtime(bot.bot_id)
    (root / "tools/stage-tool.sh").chmod(0o644)
    (root / ".agents/skills/stale").mkdir()
    (root / ".agents/skills/stale/SKILL.md").write_text("unexpected")
    (root / ".codex/config.toml").unlink()
    (root / "AGENTS.override.md").write_text("operator notes")
    assert _audit(published) >= {"native_tools", "native_skills", "native_settings", "native_guidance_conflict"}


def test_redirected_settings_do_not_read_an_unmanaged_file(published):
    case, _, bot = published
    settings = case.paths.bot_runtime(bot.bot_id) / ".codex/config.toml"
    before = settings.rename(settings.with_name("unmanaged.toml"))
    settings.symlink_to(before)
    assert "native_render_unavailable" in _audit(published)
