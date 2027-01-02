"""Private native bot files must come from the same role and staged grants."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

import pytest
import yaml

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from claudlobby import codex_config, codex_permissions, config_staging
from claudlobby.config_plan import PlanError
from tests.conftest import constructed_env
from tests.test_fleet_equipment import _manifest, _tree, _write, equipped, staging_case  # noqa: F401
from tests.test_git_update import update  # noqa: F401


def _edit(case, change):
    doc = yaml.safe_load(case.paths.fleet_yaml.read_text())
    change(doc["fleet"])
    case.paths.fleet_yaml.write_text(yaml.safe_dump(doc))


def _settings(preview, root):
    data, mode = preview.files[root / ".codex/config.toml"]
    assert mode == 0o600
    return tomllib.loads(data.decode())


def test_both_dialects_share_staging_and_keep_private_state(equipped):  # noqa: F811
    case = equipped
    _manifest(case, worker="codex")
    _edit(case, lambda f: f["bots"]["primary-worker"].update(model="sample-model", effort="high"))
    home = case.paths.fleet_state / "codex/primary-worker"
    home.mkdir(parents=True, mode=0o700)
    _write(home / "config.toml", "# private native preferences\n")
    _write(home / "sessions/history", "private history\n")
    before = _tree(case.root)
    preview = config_staging.render_native_files(case.paths)
    manager, worker = preview["primary-manager"], preview["primary-worker"]
    leader, root = [case.paths.bot_runtime(name) for name in ("primary-manager", "primary-worker")]
    assert all(leader / path in manager.files for path in (
        "CLAUDE.md", ".claude/settings.local.json", ".mcp.json", ".claude/skills/fleet-ops/SKILL.md"))
    assert leader / "AGENTS.md" not in manager.files and not manager.holds
    assert all(root / path in worker.files for path in (
        "AGENTS.md", ".agents/skills/stage-skill/SKILL.md", "tools/stage-tool.sh",
        "com.primary.primary-worker.service", "com.primary.primary-worker.plist"))
    assert worker.files[root / ".agents/skills/stage-skill/data/sample.bin"][0] == b"\x00\xff\n"
    assert worker.files[root / "tools/stage-tool.sh"][1] == 0o755
    assert worker.files[root / "tools/github-signature.json"][1] == 0o644
    assert worker.links[root / ".cli/bin/claudlobby"] == case.package.installation.cli
    assert all(root / path not in worker.files for path in ("CLAUDE.md", ".mcp.json", ".claude/settings.local.json"))
    assert {p for p in worker.files if not p.is_relative_to(root)} == {home / "hooks.json"}
    assert worker.files[home / "hooks.json"][1] == 0o600
    hooks = json.loads(worker.files[home / "hooks.json"][0])["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "PreToolUse"}
    guard, = hooks["PreToolUse"]
    assert re.search(guard["matcher"], "mcp__codex_tui__get_worktree_creation_status")
    assert re.search(guard["matcher"], "mcp__codex_tui__create_thread")
    assert not re.search(guard["matcher"], "mcp__sample__read")
    assert not re.search(guard["matcher"], "mcp__codex_tui_extra__read")
    handler, = guard["hooks"]
    assert handler["type"] == "command"
    result = subprocess.run(["/bin/sh", "-c", handler["command"]], input="{}", text=True,
                            capture_output=True, check=True, env=constructed_env())
    decision = json.loads(result.stdout)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse" and decision["permissionDecision"] == "deny"
    assert "codex_tui" in decision["permissionDecisionReason"]
    assert shlex.split(hooks["UserPromptSubmit"][0]["hooks"][0]["command"]) == [
        "/bin/bash", str(case.package.runtime_native / "plane-dispatch-in.sh")]
    settings = _settings(worker, root)
    assert settings["model"] == "sample-model" and settings["model_reasoning_effort"] == "high"
    assert settings["default_permissions"] == "claudlobby_read_only"
    assert not {"sandbox_mode", "sandbox_workspace_write"}.intersection(settings)
    assert settings["approval_policy"] == "never"
    assert settings["permissions"][settings["default_permissions"]]["network"]["enabled"] is False
    assert b"CLAUDLOBBY_AGENT_CLI=codex" in worker.files[root / "bot.conf"][0]
    assert b"CLAUDE_FLAGS" not in worker.files[root / "bot.conf"][0]
    assert "agent_cli" in worker.holds
    assert _tree(case.root) == before
    with pytest.raises(PlanError, match="invalid fleet configuration"):
        config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)


def _attach(case):
    _manifest(case, default="codex")
    fragment = {
        "_env_contract": {"KEY": {"scope": "instance", "default_tier": "bot", "secret": True}},
        "_permissions_contract": {"tools": ["read", "write", "erase"], "read_only_tools": ["read"]},
        "sample": {"command": "sample-server", "args": ["hello world"], "env": {"SAMPLE_KEY": "${KEY}"}},
    }
    _write(case.root / "library/mcp/sample.json", json.dumps(fragment))
    _write(case.root / "library/integrations/sample.md",
           "---\ntitle: Sample\ntool_grants: [mcp__sample__read]\n---\n# Sample\nCheck a sample.\n")

    def setup(f):
        f["defaults"].update(model="sample-model", effort="medium", auto_compact_window=240000)
        f["bots"]["primary-worker"].update(
            connectors=[{"sample": {"instances": ["east", "west"]}}],
            tool_permissions={"allow": ["mcp__sample-east__write", "mcp__sample-west__write"],
                              "deny": ["mcp__sample-west__write"]})

    _edit(case, setup)


def test_two_instances_use_separate_grants_and_credentials(equipped, monkeypatch):  # noqa: F811
    _attach(equipped)
    monkeypatch.setenv("SAMPLE_EAST_KEY", "locally-injected-marker")
    preview = config_staging.render_native_files(equipped.paths)
    lead, worker = preview["primary-manager"], preview["primary-worker"]
    root = equipped.paths.bot_runtime("primary-worker")
    assert not any(b"locally-injected-marker" in content for content, mode in worker.files.values())
    manager_home = equipped.paths.fleet_state / "codex/primary-manager"
    hooks = json.loads(lead.files[manager_home / "hooks.json"][0])["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit", "PreToolUse"}
    assert hooks["PreToolUse"] == json.loads(
        worker.files[equipped.paths.fleet_state / "codex/primary-worker/hooks.json"][0]
    )["hooks"]["PreToolUse"]
    capture = shlex.split(hooks["SessionStart"][0]["hooks"][0]["command"])
    assert capture[-3:-1] == [str(equipped.paths.bot_runtime("primary-manager")), "com.primary.primary-manager"]
    assert "coordinator" in lead.holds and "connectors" in worker.holds
    assert "mcp_servers" not in _settings(lead, equipped.paths.bot_runtime("primary-manager"))
    settings = _settings(worker, root)
    assert settings["model_auto_compact_token_limit"] == 240000
    servers = settings["mcp_servers"]
    assert set(servers) == {"sample-east", "sample-west"}
    for side in ("east", "west"):
        server = servers["sample-" + side]
        assert set(server["env_vars"]) == {"BOT_ID", "FLEET_NAME", "CLAUDLOBBY_ROOT", f"SAMPLE_{side.upper()}_KEY"}
        assert server["cwd"] == str(root) and server["enabled"]
        assert server["args"][-2:] == ["sample-server", "hello world"]
        assert server["default_tools_approval_mode"] == "prompt"
    assert servers["sample-east"]["enabled_tools"] == ["read", "write"]
    assert servers["sample-west"]["enabled_tools"] == ["read"]
    assert servers["sample-west"]["disabled_tools"] == ["erase", "write"]
    assert "write" not in servers["sample-west"]["tools"]


@pytest.mark.parametrize("name", ["codex_tui", "codex-tui"])
def test_codex_terminal_namespace_cannot_be_claimed_by_a_connector(equipped, name):  # noqa: F811
    _manifest(equipped, worker="codex")
    _write(equipped.root / f"library/mcp/{name}.json", json.dumps({
        "_permissions_contract": {"tools": ["read"], "read_only_tools": ["read"]},
        name: {"command": "sample-server"},
    }))
    _write(equipped.root / f"library/integrations/{name}.md",
           f"---\ntitle: Sample\ntool_grants: [mcp__{name}__read]\n---\n# Sample\nRead a sample.\n")
    _edit(equipped, lambda f: f["bots"]["primary-worker"].update(connectors=[name]))
    with pytest.raises(ValueError, match="reserved.*codex_tui"):
        config_staging.render_native_files(equipped.paths)


def test_stdio_args_resolve_only_whole_fleet_paths(equipped, monkeypatch):  # noqa: F811
    _attach(equipped)
    monkeypatch.setenv("FLEET_ROOT", "/different")
    fragment = equipped.root / "library/mcp/sample.json"
    server = json.loads(fragment.read_text())
    server["sample"]["args"] = ["${FLEET_ROOT}/backend.py", "$BOT_DIR/tools/local", "stdio"]
    _write(fragment, json.dumps(server))
    worker = config_staging.render_native_files(equipped.paths)["primary-worker"]
    root = equipped.paths.bot_runtime("primary-worker")
    for table in _settings(worker, root)["mcp_servers"].values():
        assert table["args"][-3:] == [
            str(equipped.paths.fleet_config_dir / "backend.py"), str(root / "tools/local"), "stdio"]
    for invalid in ("${FLEET_ROOT}/../other", "$BOT_DIR/${KEY}", "${FLEET_ROOT}/$(echo unsafe)"):
        server["sample"]["args"] = [invalid]
        _write(fragment, json.dumps(server))
        with pytest.raises(ValueError, match="argument|anchor|path"):
            config_staging.render_native_files(equipped.paths)


def test_filter_denial_precedes_ask_and_allow_and_disables_empty_servers():
    grants = {"allow": ["mcp__a__*"], "ask": ["mcp__a__save"], "deny": ["mcp__a__erase"]}
    table = codex_config._tool_filter("a", ["list", "save", "erase"], grants)
    assert table["disabled_tools"] == ["erase"] and table["enabled_tools"] == ["list", "save"]
    assert table['tools."list".approval_mode'] == "approve"
    assert 'tools."save".approval_mode' not in table
    grants["deny"] = ["mcp__a__*"]
    table = codex_config._tool_filter("a", ["list", "save", "erase"], grants)
    assert not table["enabled"] and table["enabled_tools"] == []


def test_remote_instance_uses_references_and_round_trips_quoted_names():
    table = codex_config._transport({
        "type": "http", "url": "https://sample.invalid/mcp", "headers": {
            "Authorization": "Bearer ${NORTH_KEY}", "X-Team": "${NORTH_TEAM}"}}, Path("/example"))
    native = tomllib.loads("\n".join(f"{k} = {codex_config._value(v)}" for k, v in table.items()))
    assert native == {"url": "https://sample.invalid/mcp", "bearer_token_env_var": "NORTH_KEY",
                      "env_http_headers": {"X-Team": "NORTH_TEAM"}}


@pytest.mark.parametrize("server", [
    {"url": "https://sample.invalid/?key=sample-private-marker"},
    {"url": "https://sample.invalid", "headers": {"Authorization": "Bearer sample-private-marker"}},
    {"command": "sample", "args": ["${KEY}"]},
    {"command": "sample", "args": [], "env": {"KEY": "sample-private-marker"}},
    {"command": "sample", "env": {"PATH": "${KEY}"}},
    {"command": "sample", "env": {"KEY": "${CLAUDLOBBY_ROOT}"}},
    {"command": "sample", "env": {"A": "${B}", "B": "${C}"}},
    {"url": "https://sample.invalid", "headers": {"X-Key": "${A}", "x-key": "${B}"}},
    {"type": "sse", "url": "https://sample.invalid"},
])
def test_untranslatable_transports_fail_without_echoing_values(server):
    with pytest.raises(ValueError) as exc:
        codex_config._transport(server, Path("/example"))
    assert "sample-private-marker" not in str(exc.value)


def test_removing_an_instance_and_then_all_servers_replaces_the_table(equipped):  # noqa: F811
    _attach(equipped)
    root = equipped.paths.bot_runtime("primary-worker")

    def render():
        preview = config_staging.render_native_files(equipped.paths)["primary-worker"]
        return _settings(preview, root).get("mcp_servers", {})

    assert set(render()) == {"sample-east", "sample-west"}
    _edit(equipped, lambda f: f["bots"]["primary-worker"].update(
        connectors=[{"sample": {"instances": ["west"]}}], tool_permissions={}))
    assert set(render()) == {"sample-west"}
    _edit(equipped, lambda f: f["bots"]["primary-worker"].update(connectors=[]))
    assert not render()


def test_disposable_publication_matches_preview_without_enrolling_services(update):  # noqa: F811
    from dataclasses import replace
    from types import SimpleNamespace

    from claudlobby import composer, config, config_install
    from claudlobby.config_plan import ConfigPlanBuilder, read_rendered
    from claudlobby.context import Context
    from tests.package_fixtures import source_package
    from tests.test_config_install import _publication_store
    from tests.test_config_staging import _fleet

    installation, revision, _, _ = update
    root = installation.data_root
    package = replace(source_package(), artifact_id="", source_revision=revision, installation=installation)
    paths = _fleet(root, root, "primary", package)
    case = SimpleNamespace(paths=paths, root=root)
    _attach(case)
    _write(root / "library/skills/stage-skill/SKILL.md",
           "---\nname: stage-skill\ndescription: Read one sample\n---\n# Sample\nRead data.\n")
    _write(root / "library/skills/stage-skill/sample.txt", "fixture resource\n")
    directory = paths.bot_runtime("primary-worker")
    home = paths.fleet_state / "codex/primary-worker"
    home.mkdir(parents=True, mode=0o700)
    _write(home / "config.toml", "# private preferences\n")
    _write(home / "sessions/history", "preserve\n")
    _write(directory / ".agents/skills/old/SKILL.md", "old bundle\n")
    _write(directory / "tools/old-tool.sh", "old tool\n")
    _write(directory / ".codex/config.toml", '[mcp_servers.retired]\ncommand = "retired"\n')
    personal = directory / ".codex/rules/personal.rules"
    _write(personal, "# operator policy\n")
    preview = config_staging.render_native_files(paths)
    # A disposable publication exercises the updater's byte/mode and recovery
    # contracts. No launch, trust action or public activation request.
    fleet, defaults = config.load_fleet(paths.fleet_yaml)
    builder = ConfigPlanBuilder(root, ("primary",), effects={"units": [], "bot_paths": {}})
    builder.input_content(paths.fleet_yaml)
    for bot in fleet.bots.values():
        holds = config_staging._bot(builder, Context(paths, fleet, defaults), bot,
            composer.bot_boot_delay_s(bot, fleet, paths), None, None,
            committed_trees={}, preview=True)
        assert "agent_cli" in holds
    plan = builder.freeze(revision)
    with _publication_store(plan, installation) as store:
        assert config_install.prepare_publication(plan, store) == "prepared"
        assert not (directory / "AGENTS.md").exists()
        request = store.load()["request_id"]
    with _publication_store(read_rendered(root, plan.fingerprint), installation) as store:
        assert store.load()["request_id"] == request
        assert config_install.apply_publication(plan, store) == "applied"
        assert config_install.apply_publication(plan, store) == "applied"
    for output in preview.values():
        for file, (data, mode) in output.files.items():
            assert file.read_bytes() == data and file.stat().st_mode & 0o777 == mode, file
        for link, target in output.links.items():
            assert link.readlink() == target
    assert personal.read_text() == "# operator policy\n"
    assert not (directory / ".agents/skills/old").exists()
    assert not (directory / "tools/old-tool.sh").exists()
    assert "retired" not in (directory / ".codex/config.toml").read_text()
    assert (home / "config.toml").read_text() == "# private preferences\n"
    assert (home / "sessions/history").read_text() == "preserve\n"
    assert (home.stat().st_mode & 0o777) == 0o700


def test_launcher_receives_only_the_selected_instance_reference(equipped, tmp_path):  # noqa: F811
    _attach(equipped)
    root = equipped.paths.bot_runtime("primary-worker")
    preview = config_staging.render_native_files(equipped.paths)["primary-worker"]
    native = equipped.package.runtime_native
    native.mkdir(exist_ok=True, parents=True)
    launcher = Path(__file__).parents[1] / "claudlobby/_runtime_scripts/connector-launch.py"
    if not (native / launcher.name).exists():
        shutil.copy2(launcher, native)
    fake = tmp_path / "sample-server"
    fake.write_text('#!/bin/sh\n[ "$#" = 1 ] || exit 2\nprintf "%s\\n" "$1" "$SAMPLE_KEY" "$BOT_ID"\n')
    fake.chmod(0o755)
    values = {"SAMPLE_EAST_KEY": "east; echo unexpected", "SAMPLE_WEST_KEY": "west $()",
              "BOT_ID": "primary-worker", "FLEET_NAME": "primary", "CLAUDLOBBY_ROOT": equipped.root}
    for name, table in _settings(preview, root)["mcp_servers"].items():
        selected = {key: values[key] for key in table["env_vars"]}
        env = constructed_env(PATH=str(tmp_path) + os.pathsep + os.environ["PATH"], **selected)
        proc = subprocess.run([table["command"], *table["args"]], env=env, capture_output=True,
                              text=True, timeout=10, check=True)
        marker = values["SAMPLE_EAST_KEY" if name.endswith("east") else "SAMPLE_WEST_KEY"]
        assert proc.stdout.splitlines() == ["hello world", marker, "primary-worker"]


def test_effective_operating_policy_and_explicit_skill_switch(equipped):  # noqa: F811
    _manifest(equipped, worker="codex")

    def settings(fleet):
        fleet["defaults"].update(observability={"dispatch_deadline": 0, "pulse_interval": 321})
        fleet["bots"]["primary-worker"].update(skill_overrides={"stage-skill": "off"},
                                              auto_compact_window="auto")

    _edit(equipped, settings)
    preview = config_staging.render_native_files(equipped.paths)
    root = equipped.paths.bot_runtime("primary-worker")
    for bot, result in preview.items():
        conf = result.files[equipped.paths.bot_runtime(bot) / "bot.conf"][0]
        assert b"OBSERVABILITY_DISPATCH_DEADLINE=0\n" in conf
        assert b"OBSERVABILITY_PULSE_INTERVAL=321\n" in conf
        assert b"WORKSTREAM_LEASE_DAYS=" in conf
        assert b"PLANE_EMIT_DISABLED=1" in conf
    worker = preview["primary-worker"]
    cfg = _settings(worker, root)
    assert "model_auto_compact_token_limit" not in cfg
    assert cfg["skills"]["config"] == [{"path": str(root / ".agents/skills/stage-skill/SKILL.md"), "enabled": False}]
    assert "skill_overrides" in worker.holds
    assert "telegram" not in worker.holds
    assert "tool_permissions" in worker.holds  # inherited fixture denies writes
    assert cfg["tui"]["show_tooltips"] is False


def test_translation_table_covers_each_resolved_field_once():
    from collections import Counter
    from dataclasses import fields
    import re

    from claudlobby.config import BotConfig, FleetConfig

    doc = (Path(__file__).parents[1] / "documentation/architecture/agent-cli-files.md").read_text()
    for title, model in (("Bot", BotConfig), ("Fleet", FleetConfig)):
        section = doc.split(f"## {title} fields\n", 1)[1].split("\n## ", 1)[0]
        keys = [key for row in section.splitlines() if row.startswith("| `")
                for key in re.findall(r"`([^\x60]+)`", row.split("|")[1])]
        assert Counter(keys) == Counter(field.name for field in fields(model))


def test_native_preview_reports_only_the_affected_bots_instruction_conflicts(equipped):  # noqa: F811
    case = equipped
    _manifest(case, worker="codex")
    worker = case.paths.bot_runtime("primary-worker")
    home = case.paths.fleet_state / "codex/primary-worker"
    home.mkdir(parents=True, mode=0o700)
    _write(worker / "AGENTS.override.md", "private override")
    _write(home / "AGENTS.md", "additional instructions")
    _write(case.paths.bot_runtime("primary-manager") / "AGENTS.override.md", "unrelated")
    before = _tree(case.root)
    preview = config_staging.render_native_files(case.paths)
    assert not preview["primary-manager"].holds
    result = preview["primary-worker"]
    assert "unexpected AGENTS.override.md in the bot root" in result.holds
    assert "unexpected AGENTS.md in the private home" in result.holds
    assert worker / "AGENTS.md" in result.files
    assert home / "AGENTS.md" not in result.files and worker / "AGENTS.override.md" not in result.files
    assert _tree(case.root) == before


@pytest.mark.parametrize("linux", [False, True])
def test_each_profile_denies_shared_data_and_opens_only_its_bot(equipped, monkeypatch, linux):  # noqa: F811
    monkeypatch.setattr(codex_permissions, "_LINUX", linux)
    _manifest(equipped, default="codex")
    preview = config_staging.render_native_files(equipped.paths)
    for name in ("primary-manager", "primary-worker"):
        directory = equipped.paths.bot_runtime(name)
        settings = _settings(preview[name], directory)
        profile = settings["permissions"]["claudlobby_read_only"]
        assert profile["network"]["enabled"] is False
        assert profile["filesystem"] == ({
            ":minimal": "read", str(directory / "AGENTS.md"): "read",
            str(directory / ".agents/skills"): "read", str(directory / "tools"): "read",
        } if linux else {
            ":minimal": "read", ":tmpdir": "deny", "/tmp": "deny", "/private/tmp": "deny",
            "/var/tmp": "deny", "/private/var/tmp": "deny",
            str(equipped.paths.root): "deny", str(directory): "read", str(directory / ".env"): "deny",
        })


def test_native_command_rules_follow_role_and_revocation(equipped):  # noqa: F811
    _manifest(equipped, default="codex")
    paths = equipped.paths

    def rules(preview, bot):
        data, mode = preview[bot].files[paths.bot_runtime(bot) / ".codex/rules/claudlobby.rules"]
        assert mode == 0o600
        return data.decode().splitlines()

    def line(operation, decision):
        argv = ["claudlobby", "--json", *operation.split()]
        return f'prefix_rule(pattern={json.dumps(argv)}, decision="{decision}")'

    preview = config_staging.render_native_files(paths)
    manager = rules(preview, "primary-manager")
    worker = rules(preview, "primary-worker")
    common = ["task admit", "assignment accept", "assignment complete", "message receipt", "assignment show"]
    lead = ["task assign", "assignment deliver"]
    assert sorted(manager) == sorted(line(op, "allow") for op in common + lead)
    assert sorted(worker) == sorted([line(op, "allow") for op in common] + [line(op, "forbidden") for op in lead])
    _edit(equipped, lambda f: f["bots"]["primary-worker"].update(tool_permissions={
        "allow": ["Bash(claudlobby --json task assign *)"],
        "deny": ["Bash(claudlobby --json assignment complete *)"],
    }))
    narrowed = config_staging.render_native_files(paths)
    assert rules(narrowed, "primary-manager") == manager
    assert rules(narrowed, "primary-worker") == [
        line("assignment complete", "forbidden") if row == line("assignment complete", "allow") else row
        for row in worker
    ]


def test_default_git_guards_do_not_withdraw_the_worker_assignment(equipped):  # noqa: F811
    from dataclasses import replace

    _manifest(equipped, worker="codex")
    name = "primary-worker"

    def restrict(fleet):
        fleet["system_defaults"]["guardrails"] = True
        fleet["bots"][name].update(model="fixture-model", effort="low", tool_permissions={
            "deny": ["Bash(claudlobby --json task admit *)"]})

    _edit(equipped, restrict)
    context = config_staging.native_context(equipped.paths)
    preview = config_staging.render_native_files(equipped.paths)[name]
    may = codex_config.worker_permissions(replace(context, bot_id=name), preview.files.__getitem__)
    assert may["allow"] == ["assignment accept", "assignment complete", "message receipt", "assignment show"]
    assert set(may["deny"]) == {"task admit", "task assign", "assignment deliver", "git push", "git -c", "git -C"}
    data = preview.files[equipped.paths.bot_runtime(name) / ".codex/rules/claudlobby.rules"][0].decode()
    for verb in ("push", "-c", "-C"):
        assert f'prefix_rule(pattern=["git", "{verb}"], decision="forbidden")' in data


@pytest.mark.parametrize("kind,restriction", [
    ("ask", "Bash(claudlobby --json assignment accept *)"),
    ("deny", "Bash(claudlobby --json assignment *)"),
    ("deny", "Bash"),
    ("deny", "Bash(claudlobby --json assignment accept example)"),
])
def test_command_rules_do_not_expand_an_approval_or_denial(equipped, kind, restriction):  # noqa: F811
    from claudlobby import config

    _manifest(equipped, default="codex")
    fleet, _ = config.load_fleet(equipped.paths.fleet_yaml)
    worker = fleet.bots["primary-worker"]
    policy = {"allow": ["Bash", "Bash(claudlobby --json assignment accept *)"], kind: [restriction]}
    rules = codex_config._task_rules(worker, fleet, policy)
    assert rules.count('decision="forbidden"') == 7
    assert 'decision="allow"' not in rules


def test_receipt_and_assignment_reads_follow_the_resolved_grants(equipped):  # noqa: F811
    from claudlobby import config

    _manifest(equipped, default="codex")
    fleet, _ = config.load_fleet(equipped.paths.fleet_yaml)
    worker = fleet.bots["primary-worker"]
    receipt = "Bash(claudlobby --json message receipt *)"
    show = "Bash(claudlobby --json assignment show *)"
    for policy, expected in (
        ({"allow": ["Bash"]}, []),
        ({"allow": [receipt, show], "deny": [receipt]}, ["assignment show"]),
        ({"allow": [receipt, show], "ask": [show]}, ["message receipt"]),
        ({"allow": [receipt], "deny": ["Bash(claudlobby --json message receipt example)"]}, []),
    ):
        decisions = codex_config._task_decisions(worker, fleet, policy)
        assert [" ".join(argv[2:]) for decision, argv in decisions if decision == "allow"] == expected


def test_owner_render_follows_the_mixed_manifest_without_publishing(equipped, monkeypatch, capsys):  # noqa: F811
    from claudlobby import context
    from claudlobby.__main__ import main

    case = equipped
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _manifest(case, default="codex", manager="claude")
    _edit(case, lambda f: f["bots"]["primary-worker"].update(model="sample-model", effort="high"))
    _write(case.root / "library/skills/stage-skill/data/extra.txt", "private-resource-text")
    before = _tree(case.root)
    command = ["--root", str(case.root), "config", "validate", "--render"]
    assert main([*command, "--json"]) == 4
    captured = capsys.readouterr()
    answer = json.loads(captured.out)
    assert answer["error"]["code"] == "conflict"
    assert "private-resource-text" not in captured.out + captured.err
    assert any("execution adapter not shipped" in error for error in answer["data"]["errors"])
    assert answer["data"]["render_scope"] == "managed"
    assert "model-unknown" not in answer["data"]["warning_categories"]
    rows = {item["bot"]: item for item in answer["data"]["render"]}
    lead, worker = rows["primary-manager"], rows["primary-worker"]
    assert (lead["agent_cli"], lead["instructions"], lead["holds"]) == ("claude", "CLAUDE.md", [])
    assert (worker["agent_cli"], worker["instructions"]) == ("codex", "AGENTS.md")
    assert worker["settings"] == [".codex/config.toml", ".codex/rules/claudlobby.rules"]
    assert worker["instruction_bytes"] > 0 and worker["skill_bundles"] == 2
    assert worker["executable_tools"] == 2
    assert "agent_cli" in worker["holds"] and "tool_permissions" in worker["holds"]
    assert main(command) == 4
    captured = capsys.readouterr()
    assert "primary-worker (codex)  AGENTS.md" in captured.err
    assert "primary-manager (claude)  CLAUDE.md" in captured.err
    assert _tree(case.root) == before
    (case.root / "library/skills/stage-skill/data/extra.txt").unlink()
    _manifest(case, default="codex")
    assert main([*command, "--json"]) == 4
    both = json.loads(capsys.readouterr().out)["data"]["render"]
    assert [row["instructions"] for row in both] == ["AGENTS.md", "AGENTS.md"]
    assert both[1]["skill_files"] == worker["skill_files"] - 1


def test_owner_render_keeps_failures_local_and_withholds_template_text(equipped, monkeypatch, capsys):  # noqa: F811
    from claudlobby import context
    from claudlobby.__main__ import main

    case = equipped
    monkeypatch.setattr(context, "get_resources", lambda: case.package)
    _manifest(case, worker="codex")
    _write(case.root / "library/skills/stage-skill/SKILL.md",
           "---\nname: stage-skill\ndescription: Sample\ncontext: fork\n---\nprivate-skill-body\n")
    command = ["--root", str(case.root), "--json", "config", "validate", "--render"]
    assert main(command) == 4
    captured = capsys.readouterr()
    lead, worker = json.loads(captured.out)["data"]["render"]
    assert lead["state"] == "rendered" and worker == {
        "bot": "primary-worker", "agent_cli": "codex", "state": "failed"}
    assert "private-skill-body" not in captured.out + captured.err
    for flag in ["--runtime", "--write"]:
        assert main([*command, flag]) == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_argument"


def test_project_preview_uses_the_packaged_library_without_a_service_manager(tmp_path, capsys):
    from claudlobby.__main__ import main

    root = tmp_path / "team"
    manifest = _write(root / "fleet.yaml", """fleet:
  name: example
  manager: lead
  system_defaults: false
  defaults:
    agent_cli: codex
  bots:
    lead:
      agent_cli: claude
      channels: []
      expertise: [project-team-lead]
    worker:
      expertise: [local-project]
      model: sample-model
      effort: high
""")
    command = ["--root", str(root), "--json", "config", "validate", "--render"]

    def inspect():
        before = _tree(root)
        assert main(command) == 4
        data = json.loads(capsys.readouterr().out)["data"]
        assert data["render_scope"] == "project"
        assert _tree(root) == before
        return data

    data = inspect()
    assert [row["instructions"] for row in data["render"]] == ["CLAUDE.md", "AGENTS.md"]
    assert data["render"][1]["settings"] == [".codex/config.toml", ".codex/rules/claudlobby.rules"]
    assert "channels" not in data["render"][1]["holds"]
    assert "agent_cli" in data["render"][1]["holds"]
    original = manifest.read_text()
    manifest.write_text(original.replace("sample-model", "sonnet"))
    data = inspect()
    assert any("check model and effort for codex" in error for error in data["errors"])
    assert data["render"][1]["state"] == "failed"
    manifest.write_text(original.replace("[local-project]", "[oversized]"))
    _write(root / "library/expertise/oversized.md", "# Extra\n" + "界" * 11000)
    data = inspect()
    assert any("AGENTS.md exceeds 32768 bytes" in error for error in data["errors"])
    assert data["render"][0]["state"] == "rendered" and data["render"][1]["state"] == "failed"
