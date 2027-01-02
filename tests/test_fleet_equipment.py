"""The manifest selects native bot equipment independently of execution admission."""

import json
import subprocess

import pytest
import yaml

from claudlobby import composer, config, config_staging
from claudlobby.config_plan import PlanError
from tests.test_config_staging import _changes, _files, _tree, _write, staging_case  # noqa: F401


def _manifest(case, *, default=None, manager=None, worker=None):
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    fleet = doc["fleet"]
    if default:
        fleet["defaults"]["agent_cli"] = default
    for role, cli in (("manager", manager), ("worker", worker)):
        bot = fleet["bots"][f"primary-{role}"]
        if cli:
            bot["agent_cli"] = cli
        else:
            bot.pop("agent_cli", None)
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))


@pytest.fixture
def equipped(staging_case):  # noqa: F811
    case = staging_case
    lib = case.root / "library"
    _write(lib / "principles/review.md", "# Review\nInspect the middle for {{BOT_ID}}.\n")
    _write(lib / "voices/precise.md", "---\nname: Precise\n---\nCheck each fact.\n")
    _write(lib / "skills/stage-skill/SKILL.md",
           "---\nname: stage-skill\ndescription: Read a sample\ntool_grants: [Read]\n"
           "---\n# Sample\nRead `data/sample.bin` before running `scripts/run.sh`.\n")
    resource = lib / "skills/stage-skill/data/sample.bin"
    resource.parent.mkdir()
    resource.write_bytes(b"\x00\xff\n")
    _write(lib / "tools/stage-tool/tool.yaml", "type: script\nparams:\n  label: {default: plain}\n")
    _write(lib / "tools/stage-tool/stage-tool.sh.j2",
           "#!/bin/sh\necho '{{ bot_id }} {{ label }}'\n")
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    fleet = doc["fleet"]
    fleet["defaults"]["principles"] = ["review"]
    worker = fleet["bots"]["primary-worker"]
    worker["voice"] = "voices/precise.md"
    worker["tools"] = [{"stage-tool": {"params": {"label": "verified"}}}]
    worker.pop("telegram")
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    return case


def _assert_tools(files, bot_id, *, stage_tool=False):
    expected = {"tools/gh": 0o755, "tools/github-signature.json": 0o644}
    if stage_tool:
        expected["tools/stage-tool.sh"] = 0o755
    assert {name: mode for name, (_, mode) in files.items() if name.startswith("tools/")} == expected
    signature = json.loads(files["tools/github-signature.json"][0])
    assert (signature["fleet"], signature["bot"]) == ("primary", bot_id)


def test_mixed_manifest_renders_only_requested_equipment(equipped, tmp_path):
    case = equipped
    _manifest(case, worker="codex")
    before = _tree(case.root)
    bots = config_staging.render_fleet_equipment(case.paths)
    manager, worker = bots["primary-manager"], bots["primary-worker"]
    assert "CLAUDE.md" in manager and "AGENTS.md" not in manager
    assert ".claude/skills/fleet-ops/SKILL.md" in manager
    assert not any("stage-skill" in path for path in manager)
    _assert_tools(manager, "primary-manager")
    _assert_tools(worker, "primary-worker", stage_tool=True)
    assert all(path == "AGENTS.md" or path.startswith((".agents/skills/", "tools/")) for path in worker)
    guide = worker["AGENTS.md"][0].decode()
    for fragment in ("Check each fact.", "Read the assigned task.", "Inspect the middle for primary-worker.",
                     "$fleet-ops", "message receipt MESSAGE_ID --destination primary/primary-worker",
                     ".agents/skills/fleet-ops/command-reference.md"):
        assert fragment in guide
    for fragment in (".claude/", "Claude Code prompt", "set +H", "Your settings deny", "tool_grants:"):
        assert fragment not in guide
    assert ".agents/skills/fleet-ops/command-reference.md" in worker
    skill = worker[".agents/skills/stage-skill/SKILL.md"][0]
    assert b"name: stage-skill" in skill and b"data/sample.bin" in skill
    assert b"tool_grants:" not in skill
    assert worker[".agents/skills/stage-skill/data/sample.bin"][0] == b"\x00\xff\n"
    assert worker[".agents/skills/stage-skill/scripts/run.sh"][1] == 0o755
    content, mode = worker["tools/stage-tool.sh"]
    assert mode == 0o755
    script = tmp_path / "tool"
    script.write_bytes(content)
    script.chmod(mode)
    assert subprocess.check_output([script], env={}) == b"primary-worker verified\n"
    assert before == _tree(case.root)

    fleet, _ = config.load_fleet(case.paths.fleet_yaml)
    with pytest.raises(ValueError, match="no execution adapter"):
        composer.compose_bot(fleet.bots["primary-worker"], fleet, case.paths)
    with pytest.raises(PlanError, match="invalid fleet configuration"):
        config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    assert not case.paths.bot_runtime("primary-worker").exists()


def test_inherited_and_overridden_runtime_recompose_from_source(equipped):
    case = equipped
    _manifest(case, default="codex")
    original = config_staging.render_fleet_equipment(case.paths)
    assert all("AGENTS.md" in files and "CLAUDE.md" not in files for files in original.values())
    assert b"Inspect the middle for primary-manager." in original["primary-manager"]["AGENTS.md"][0]
    _assert_tools(original["primary-manager"], "primary-manager")
    _manifest(case, manager="claude")
    mixed = config_staging.render_fleet_equipment(case.paths)
    assert mixed["primary-worker"] == original["primary-worker"]
    assert "CLAUDE.md" in mixed["primary-manager"]
    _write(case.root / "library/principles/review.md", "# Review\nNow check the last step.\n")
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    worker = doc["fleet"]["bots"]["primary-worker"]
    del worker["skills"], worker["tools"]
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    updated = config_staging.render_fleet_equipment(case.paths)["primary-worker"]
    assert b"Now check the last step." in updated["AGENTS.md"][0]
    assert b"Inspect the middle" not in updated["AGENTS.md"][0]
    assert not any("stage-skill" in path for path in updated)
    _assert_tools(updated, "primary-worker")
    assert ".agents/skills/fleet-ops/SKILL.md" in updated


def test_legacy_equipment_matches_real_staging(staging_case):  # noqa: F811
    case = staging_case
    baseline = config_staging.render_fleet_equipment(case.paths)
    _manifest(case, default="claude")
    assert config_staging.render_fleet_equipment(case.paths) == baseline
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    changes = _changes(plan)
    for bot, preview in baseline.items():
        directory = case.paths.bot_runtime(bot)
        guide = changes[directory / "CLAUDE.md"]
        staged = {"CLAUDE.md": (plan.content(guide), guide.after["mode"])}
        for name in ("tools", ".claude/skills"):
            change = changes[directory / name]
            for key, data in _files(plan, change).items():
                staged[f"{name}/{key}"] = (data, change.after["files"][key]["mode"])
        assert preview == staged


@pytest.mark.parametrize("replacement,reason", [
    ("name: different", "public skill directory"),
    ("name: stage-skill\ncontext: fork", "routing is not available"),
    ("name: stage-skill\nmodel_tier: light", "routing is not available"),
])
def test_codex_never_advertises_unresolved_skill_behavior(equipped, replacement, reason):
    _manifest(equipped, default="codex")
    skill = equipped.root / "library/skills/stage-skill/SKILL.md"
    skill.write_text(skill.read_text().replace("name: stage-skill", replacement))
    with pytest.raises(PlanError, match=f"primary-worker.*stage-skill.*{reason}"):
        config_staging.render_fleet_equipment(equipped.paths)


def test_instructions_check_encoded_size_without_silent_truncation(equipped):
    _manifest(equipped, worker="codex")
    _write(equipped.root / "library/voices/precise.md", "---\nname: Precise\n---\n" + "界" * 11000)
    with pytest.raises(ValueError, match=r"primary-worker.*AGENTS.md exceeds"):
        config_staging.render_fleet_equipment(equipped.paths)


def test_missing_private_equipment_never_falls_back_to_claude(equipped):
    _manifest(equipped, worker="codex")
    voice = equipped.root / "library/voices/precise.md"
    voice.rename(voice.with_suffix(".absent"))
    with pytest.raises(ValueError, match=r"primary-worker.*missing voice"):
        config_staging.render_fleet_equipment(equipped.paths)
    voice.with_suffix(".absent").rename(voice)
    (equipped.root / "library/skills/stage-skill/SKILL.md").unlink()
    with pytest.raises(PlanError, match=r"primary-worker.*stage-skill"):
        config_staging.render_fleet_equipment(equipped.paths)


def test_third_dialect_needs_no_new_fleet_or_template_branch(equipped, monkeypatch):
    from claudlobby import agent_cli

    # A test vocabulary extension exercises the real manifest and staging loop.
    third = agent_cli.AgentCLI("GUIDE.md", ".sample/actions", "!", "terminal")
    monkeypatch.setitem(agent_cli._PROVIDERS, "sample", third)
    monkeypatch.setattr(config, "KNOWN_AGENT_CLIS", config.KNOWN_AGENT_CLIS | {"sample"})
    _manifest(equipped, default="sample", manager="claude")
    inventory = config_staging.render_fleet_equipment(equipped.paths)
    worker = inventory["primary-worker"]
    assert "CLAUDE.md" in inventory["primary-manager"]
    guide = worker["GUIDE.md"][0].decode()
    assert "!fleet-ops" in guide and "terminal tool call" in guide
    assert ".sample/actions/fleet-ops/command-reference.md" in guide
    assert all(s not in guide for s in ("AGENTS.md", ".agents/skills", ".claude/skills"))
    assert worker[".sample/actions/stage-skill/data/sample.bin"][0] == b"\x00\xff\n"
    assert worker["tools/stage-tool.sh"][1] == 0o755
    fleet, _ = config.load_fleet(equipped.paths.fleet_yaml)
    with pytest.raises(ValueError, match="no session translation"):
        third.session_args(fleet.bots["primary-worker"])


def test_session_translation_preserves_identity_and_argument_boundaries(equipped):
    from uuid import uuid4
    from claudlobby import agent_cli

    _manifest(equipped, default="codex", manager="claude")
    doc = yaml.safe_load(equipped.paths.fleet_yaml.read_text())
    doc["fleet"]["defaults"]["effort"] = "high"
    doc["fleet"]["bots"]["primary-worker"]["model"] = "sample-model"
    doc["fleet"]["bots"]["primary-manager"]["model"] = "sonnet"
    equipped.paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    fleet, _ = config.load_fleet(equipped.paths.fleet_yaml)
    session = str(uuid4())
    for name, model, resume in (
        ("primary-worker", ("--model", "sample-model", "-c", 'model_reasoning_effort="high"'), "resume"),
        ("primary-manager", ("--model", "sonnet", "--effort", "high"), "--resume"),
    ):
        bot = fleet.bots[name]
        cli = agent_cli.for_bot(bot)
        assert cli.session_args(bot) == model
        assert cli.session_args(bot, resume=session) == (*model, resume, session)
        for invalid in ("", "--last", "recent"):
            with pytest.raises(ValueError):
                cli.session_args(bot, resume=invalid)


@pytest.mark.parametrize("value", ["sonnet", "claude-other", "--unsafe", "a b", 3])
def test_codex_refuses_foreign_or_invalid_model(value):
    from claudlobby import agent_cli

    bot = config.BotConfig("worker", "Worker", [], agent_cli="codex", model=value)
    with pytest.raises(ValueError, match="select a Codex model"):
        agent_cli.for_bot(bot).session_args(bot)
