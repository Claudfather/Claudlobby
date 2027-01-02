"""Provider dispatch, terminal readiness and retained native identity."""

import hashlib
import io
import json
import os
from pathlib import Path
import shlex
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import active_config, codex_lifecycle as lifecycle, codex_permissions, config_staging, native_session
from claudlobby.composer import _scheduler_tool_path as _service_path
from claudlobby.context import Context
from claudlobby.native_session import NativeSessionError, NativeSessionPending
from claudlobby.supervision import build_supervision_spec
from tests.test_codex_startup import WORKER, _project, _start, _terminal, worker  # noqa: F401
from tests.test_fleet_equipment import equipped, staging_case  # noqa: F401


def _reviews(home, cwd, *, terminal_matcher="^mcp__codex_tui__.*$"):
    hooks = home / "hooks.json"
    config = [f'[projects.{json.dumps(str(cwd))}]', 'trust_level = "trusted"']
    definitions = json.loads(hooks.read_text())["hooks"]
    for event, name, timeout in (("session_start", "SessionStart", 12),
                                 ("pre_tool_use", "PreToolUse", 600),
                                 ("user_prompt_submit", "UserPromptSubmit", 600)):
        if name not in definitions:
            continue
        command = definitions[name][0]["hooks"][0]["command"]
        matcher = f',"matcher":{json.dumps(terminal_matcher)}' if name == "PreToolUse" else ""
        payload = (f'{{"event_name":"{event}","hooks":[{{"async":false,"command":'
                   + json.dumps(command, ensure_ascii=False)
                   + f',"timeout":{timeout},"type":"command"}}]{matcher}}}')
        version = hashlib.sha256(payload.encode()).hexdigest()
        key = json.dumps(f"{hooks}:{event}:0:0")
        config.extend([f'[hooks.state.{key}]', f'trusted_hash = "sha256:{version}"'])
    return "\n".join(config) + "\n"


@pytest.fixture
def service(worker, equipped, monkeypatch, request):  # noqa: F811
    fleet, _, _ = worker
    selected = getattr(request, "param", WORKER)
    fleet.bots[selected].agent_cli = "codex"
    paths = equipped.paths
    context = Context(paths, fleet, {}, selected)
    spec = build_supervision_spec(fleet.bots[selected], fleet, paths)
    cwd = spec.bot_dir
    (cwd / "data").mkdir(parents=True)
    (cwd / "AGENTS.md").write_text("Worker only")
    _project(paths.root, cwd)
    home = paths.fleet_state / "codex" / selected
    home.mkdir(mode=0o700, parents=True)
    files = lifecycle.render_session(context)
    (home / "hooks.json").write_text(files[home / "hooks.json"][0])
    (home / "config.toml").write_text(_reviews(home, cwd))
    binary = paths.package.installation.bin / "codex"
    binary.write_text("#!/bin/sh\nexit 97\n")
    binary.chmod(0o755)
    host = binary.with_name("codex-code-mode-host")
    host.write_bytes(b"#!/bin/sh\nexit 98\n")
    host.chmod(0o755)
    monkeypatch.setattr(lifecycle, "QUALIFIED_WORKERS", frozenset({
        (lifecycle.sys.platform, hashlib.sha256(binary.read_bytes()).hexdigest(),
         hashlib.sha256(host.read_bytes()).hexdigest())}))
    monkeypatch.setattr(lifecycle, "QUALIFIED_COORDINATORS", lifecycle.QUALIFIED_WORKERS)
    # Never resolve a synthetic service PID against an unrelated host process.
    monkeypatch.setattr(lifecycle, "_PROC", paths.root / "fixture-proc")
    monkeypatch.setattr(lifecycle, "_mac_writer", lambda pid, retained: False)
    monkeypatch.setattr(lifecycle.composer, "_scheduler_tool_path", lambda _, **kw: str(binary.parent))
    args = SimpleNamespace(directory=str(cwd), label=spec.label, tmpdir=spec.environment["TMUX_TMPDIR"])
    adapter = SimpleNamespace(package=paths.package)

    def run(action):
        args.action = action
        return lifecycle.entry(context, args, adapter)

    state = SimpleNamespace(run=run, cwd=cwd, home=home, model="fixture-model", context=context,
                            args=args, screen="", process=("42:55", "Linux:11", 55), ancestors=[55])
    monkeypatch.setattr(lifecycle, "_identity", lambda *_: state.process)
    monkeypatch.setattr(lifecycle, "_screen", lambda *_: state.screen)
    monkeypatch.setattr(lifecycle, "ancestry", lambda pid: state.ancestors)
    monkeypatch.setenv("CLAUDLOBBY_AGENT_CLI", "codex")
    return state


@pytest.fixture(params=[False, True], ids=["mac-profile", "linux-profile"])
def linux_profile(request, monkeypatch):
    monkeypatch.setattr(codex_permissions, "_LINUX", request.param)
    return request.param


@pytest.mark.parametrize("service", ["primary-manager"], indirect=True)
@pytest.mark.parametrize("worker_cli", ["claude", "codex"])
def test_coordinator_needs_its_own_qualification_and_role_grants(service, worker_cli, monkeypatch, capsys):
    from claudlobby import codex_config

    context = service.context
    fleet, paths = context.fleet, context.paths
    lead = fleet.bots[context.bot_id]
    fleet.bots[WORKER].agent_cli = worker_cli
    with monkeypatch.context() as denied:
        denied.setattr(lifecycle, "QUALIFIED_COORDINATORS", frozenset())
        assert "coordinator" in codex_config.settings_holds(lead, fleet, paths)
        with pytest.raises(NativeSessionError, match="unqualified"):
            service.run("launch")
        assert not capsys.readouterr().out
    if worker_cli == "claude":
        monkeypatch.setattr(lifecycle, "QUALIFIED_WORKERS", frozenset())
    # This test fleet inherits a required Claude plugin. The narrow Linux
    # canary explicitly declares no required plugins for either role.
    assert "plugins" in codex_config.settings_holds(lead, fleet, paths)
    fleet.plugins.required = []
    view = config_staging.preview_bot(context, lead, config_staging.fleet_switches(context))
    assert not view.holds
    assert service.cwd / "AGENTS.md" in view.files and service.cwd / "CLAUDE.md" not in view.files
    rules = view.files[service.cwd / ".codex/rules/claudlobby.rules"][0].decode()
    for action in ("task admit", "task assign", "assignment deliver"):
        command = json.dumps(["claudlobby", "--json", *action.split()])
        assert f'prefix_rule(pattern={command}, decision="allow")' in rules
    assert service.run("launch") == 0
    assert "CODEX_HOME=" + str(service.home) in capsys.readouterr().out
    lead.channels = ["unexpected"]
    assert "channels" in codex_config.settings_holds(lead, fleet, paths)


@pytest.mark.parametrize("manager,service", [("claude", WORKER), ("codex", WORKER), ("codex", "primary-manager")],
                         indirect=["service"])
def test_managed_settings_bind_native_files_and_account(service, manager):
    import yaml
    from claudlobby import config_evidence, config_install

    paths = service.context.paths
    doc = yaml.safe_load(paths.fleet_yaml.read_text())
    fleet = doc["fleet"]
    charter = paths.fleet_config_dir / "team charter.md"
    if service.context.bot_id == fleet["manager"]:
        charter.write_text("Keep the team on task.")
        fleet.update(mission="Test the charter.", mission_file=charter.name)
    fleet["plugins"] = {"include_defaults": False}
    fleet["bots"][fleet["manager"]].update(
        agent_cli=manager, model="sonnet" if manager == "claude" else "fixture-model")
    if fleet.get("mission_file"):
        paths.fleet_yaml.write_text(yaml.safe_dump(doc))
        assert "fleet.mission_file" in config_staging.render_native_files(paths)[WORKER].holds
        fleet["bots"][WORKER].update(agent_cli="claude", model="sonnet")
    paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    plan = config_staging.render_git_configuration(
        [paths], revision=paths.package.source_revision, update_intent="settings")
    proof = plan.effects["settings_proof"]
    assert all(proof.values()), [key for key, value in proof.items() if not value]
    assert plan.effects["restore_accounts"][str(service.cwd)] == str(service.home / "config.toml")
    assert str(service.home / "config.toml") in plan.inputs
    assert str(service.home / "hooks.json") not in plan.inputs
    assert config_install._shared_outputs(plan) == set()
    config_evidence.verify_connector_selection(plan, paths.package)
    assert config_evidence.account_settings_digest(plan, paths.package)

    # A native hook is owned outside the bot's project. The account next to
    # it is input only, even if an unrelated Claude home exists.
    from claudlobby.standalone import installation
    hook = service.home / "hooks.json"
    change = next(row for row in plan.changes if row.target == str(hook))
    hook.write_bytes(plan.content(change))
    hook.chmod(change.after["mode"])
    record = {"config_fingerprint": plan.fingerprint, "candidate_config": {
        "owned_outputs": [{"target": str(hook), "state": change.after}]}}

    conf = next(row for row in plan.changes if row.target == str(service.cwd / "bot.conf"))
    environment = {}
    for line in plan.content(conf).decode().splitlines():
        if line.startswith(("export CLAUDLOBBY_AGENT_CLI=", "export FLEET_MISSION_FILE=")):
            key, value = shlex.split(line)[1].split("=", 1)
            environment[key] = value

    def restore():
        installation._restored_start(paths.package.installation, record, service.cwd, environment)

    restore()
    if service.context.bot_id == fleet["manager"]:
        assert environment["FLEET_MISSION_FILE"] == str(charter)
        charter.write_text("Different charter.")
        with pytest.raises(installation.FencedError, match="charter"):
            restore()
        charter.write_text("Keep the team on task.")
    else:
        assert "FLEET_MISSION_FILE" not in environment
    hook.write_text("{}")
    with pytest.raises(installation.FencedError, match="native hook"):
        restore()
    hook.write_bytes(plan.content(change))
    (service.home / "config.toml").write_text("")
    with pytest.raises(installation.FencedError, match="account settings"):
        restore()


@pytest.mark.parametrize("manager,change", [("claude", None), ("codex", None), ("claude", "trust"), ("codex", "mode")])
def test_software_update_keeps_the_private_account_and_managed_hooks(
        linux_profile, service, equipped, manager, change):  # noqa: F811
    from claudlobby.config_plan import ConfigInputChanged
    from tests.test_config_staging import _next_settings, _published_settings

    paths = service.context.paths
    doc = yaml.safe_load(paths.fleet_yaml.read_text())
    fleet = doc["fleet"]
    fleet["plugins"] = {"include_defaults": False}
    fleet["bots"][fleet["manager"]].update(
        agent_cli=manager, model="sonnet" if manager == "claude" else "fixture-model")
    paths.fleet_yaml.write_text(yaml.safe_dump(doc))
    account = service.home / "config.toml"
    hook = service.home / "hooks.json"
    account.chmod(0o600)
    before = account.read_bytes()
    plan, current, record = _published_settings(equipped, channel=False)
    files = plan.effects["local_files"]
    assert plan.effects["settings_proof"]["launch"]
    assert files["bots"]["primary/primary-worker"] == str(account)
    assert str(account) not in plan.effects.get("accounts_after_start", {})
    assert "trusted_hash" not in json.dumps(files)
    assert str(hook) not in plan.inputs
    project = next(row for row in plan.changes if row.target == str(service.cwd / ".codex/config.toml"))
    settings = plan.content(project).decode()
    if linux_profile:
        assert f'{json.dumps(str(service.cwd / "AGENTS.md"))} = "read"' in settings
    else:
        assert '":tmpdir" = "deny"' in settings
    if change is None:
        next_plan = _next_settings(equipped, current, record, plan)
        assert next_plan.effects["local_files"]["accounts"] == files["accounts"]
        assert account.read_bytes() == before
        return
    if change == "trust":
        account.write_text(before.decode().replace('"trusted"', '"untrusted"'))
    else:
        account.chmod(0o400)
    with pytest.raises(ConfigInputChanged, match=r"config\.toml") as refusal:
        _next_settings(equipped, current, record, plan)
    assert "trusted_hash" not in str(refusal.value)


def test_server_added_after_launch_blocks_readiness(service, capsys):
    assert service.run("launch") == 0
    capsys.readouterr()
    service.screen = _terminal(str(uuid4()))
    with (service.home / "config.toml").open("a") as stream:
        stream.write('[mcp_servers.retired]\ncommand = "unused"\n')
    with pytest.raises(NativeSessionError, match="unexpected MCP server"):
        service.run("confirm")
    assert not capsys.readouterr().out
    assert native_session.read(service.cwd) is None


def test_launch_requires_the_qualified_tool_host_beside_the_cli(service, capsys):
    host = service.context.paths.package.installation.bin / "codex-code-mode-host"
    host.unlink()
    for action in ("launch", "confirm"):
        with pytest.raises(NativeSessionError, match="codex-code-mode-host"):
            service.run(action)
        assert not capsys.readouterr().out
        assert native_session.read(service.cwd) is None


def test_mac_app_checks_the_packaged_tool_host_and_never_searches_path(service, monkeypatch, tmp_path):
    context = service.context
    tools = context.paths.package.installation.bin
    package = tmp_path / "codex-cli"
    cli = package / "CodexCLI.app/Contents/MacOS/codex"
    cli.parent.mkdir(parents=True)
    (tools / "codex").rename(cli)
    (tools / "codex").symlink_to(cli)
    helper = package / "bin/codex-code-mode-host"
    helper.parent.mkdir()
    _, cli_hash, host_hash = next(iter(lifecycle.QUALIFIED_WORKERS))
    monkeypatch.setattr(lifecycle.sys, "platform", "darwin")
    monkeypatch.setattr(lifecycle, "QUALIFIED_WORKERS", frozenset({("darwin", cli_hash, host_hash)}))

    def qualified():
        return lifecycle.qualified_binary(context.paths, context.fleet, context.bot_id, str(tools))

    # A matching executable in the service path cannot qualify a missing package.
    other = tools / helper.name
    assert qualified() is None
    helper.symlink_to(other)
    assert qualified() is None
    helper.unlink()
    helper.write_bytes(other.read_bytes())
    helper.chmod(0o755)
    assert qualified() == cli
    helper.write_bytes(b"#!/bin/sh\nexit 1\n")
    assert qualified() is None
    helper.unlink()
    helper.parent.rmdir()
    helper.parent.symlink_to(tools, target_is_directory=True)
    assert qualified() is None


def test_session_hook_resolves_the_service_install_with_private_home(service, monkeypatch, tmp_path):
    from claudlobby.standalone import installation

    # The provider launches its hook with the bot's HOME. The service
    # installed Codex in the account's ~/.local/bin, outside that home.
    account = tmp_path / "account"
    target = account / ".local/bin"
    target.mkdir(parents=True)
    for name in ("codex", "codex-code-mode-host"):
        (service.context.paths.package.installation.bin / name).rename(target / name)
    monkeypatch.setattr(installation, "_account_home", lambda: account)
    monkeypatch.setenv("HOME", str(service.home))
    monkeypatch.setenv("PATH", str(service.home / "unrelated"))
    monkeypatch.setattr(lifecycle.composer, "_scheduler_tool_path", _service_path)
    event = _start(service)
    service.screen = _terminal(event["session_id"])
    assert service.run("confirm") == 0
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(event)))
    assert service.run("capture") == 0
    assert not native_session.read(service.cwd)["pending"]
    (target / "codex-code-mode-host").unlink()
    with pytest.raises(NativeSessionError, match="codex-code-mode-host"):
        service.run("confirm")


@pytest.mark.parametrize("service", [WORKER, "primary-manager"], indirect=True)
def test_supervised_session_requires_original_hook_before_resume(linux_profile, service, capsys, monkeypatch):
    monkeypatch.setenv("UNRELATED_CREDENTIAL", "fixture-only")
    assert service.run("launch") == 0
    mode, command = capsys.readouterr().out.rstrip().split("\t")
    argv = shlex.split(command)
    assert mode == "fresh" and argv[:3] == ["exec", "/usr/bin/env", "-i"]
    binary = service.context.paths.package.installation.bin / "codex"
    rules = argv[argv.index("--strict-config") + 2]
    assert (json.dumps(str(binary)) in rules) == linux_profile
    assert str(binary) not in (service.cwd / ".codex/config.toml").read_text()
    assert f"CODEX_HOME={service.home}" in argv and f"HOME={service.home}" in argv
    assert "BOT_ID=" + service.context.bot_id in argv and "CLAUDLOBBY_AGENT_CLI=codex" in argv
    assert "UNRELATED_CREDENTIAL" not in command and "--resume" not in argv
    service.screen = "Trust this folder?"
    with pytest.raises(NativeSessionPending):
        service.run("confirm")
    assert native_session.read(service.cwd) is None

    event = _start(service)
    sid = event["session_id"]
    service.screen = _terminal(sid)
    assert service.run("confirm") == 0
    pending = native_session.read(service.cwd)
    assert pending["pending"] and pending["session_id"] == sid
    with pytest.raises(NativeSessionError, match="unconfirmed"):
        service.run("launch")
    service.ancestors = [33]
    with pytest.raises(NativeSessionError, match="process tree"):
        service.run("capture")
    service.ancestors = [55]
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(dict(event, session_id=str(uuid4())))))
    with pytest.raises(NativeSessionError):
        service.run("capture")
    assert native_session.read(service.cwd) == pending
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(event)))
    assert service.run("capture") == 0
    receipt = native_session.read(service.cwd)
    assert not receipt["pending"] and receipt["transcript"] == event["transcript_path"]
    assert service.run("confirm") == 0 and native_session.read(service.cwd) == receipt
    assert service.run("launch") == 0
    mode, command = capsys.readouterr().out.rstrip().split("\t")
    assert mode == "resume" and shlex.split(command)[-2:] == ["resume", sid]
    assert rules in shlex.split(command)
    service.process = ("49:56", "Linux:12", 56)
    service.screen = _terminal(str(uuid4()))
    with pytest.raises(NativeSessionError, match="original session"):
        service.run("confirm")
    assert native_session.read(service.cwd) == receipt
    service.screen = _terminal(sid)
    assert service.run("confirm") == 0
    service.ancestors = [56]
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(dict(event, source="resume"))))
    assert service.run("capture") == 0
    assert native_session.read(service.cwd) == dict(receipt, process="49:56", provider_start="Linux:12")
    Path(event["transcript_path"]).unlink()
    with pytest.raises(NativeSessionError):
        service.run("launch")


def test_reject_changed_target_and_process(service, monkeypatch):
    service.args.label += ".other"
    with pytest.raises(NativeSessionError, match="target"):
        service.run("launch")
    service.args.label = service.args.label.removesuffix(".other")
    service.screen = _terminal(str(uuid4()))
    observations = iter((service.process, ("42:55", "Linux:12", 55)))
    monkeypatch.setattr(lifecycle, "_identity", lambda *_: next(observations))
    with pytest.raises(NativeSessionError, match="changed"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None


def test_private_pending_session_cannot_move_to_another_process_or_home(service):
    service.screen = _terminal(str(uuid4()))
    assert service.run("confirm") == 0
    pending = native_session.read(service.cwd)
    service.process = ("43:57", "Linux:13", 57)
    with pytest.raises(NativeSessionError, match="pending"):
        service.run("confirm")
    assert native_session.read(service.cwd) == pending
    with pytest.raises(NativeSessionError, match="pending"):
        service.run("capture")
    native_session._write(service.cwd, dict(pending, account=str(service.home.parent)), expected=pending)
    with pytest.raises(NativeSessionError, match="home"):
        service.run("launch")


def test_snapshot_owns_only_selected_provider_output(service):
    context = service.context

    def owns(path, kind="file"):
        return active_config._owned_output(service.cwd / path, kind, set(), set(), set(),
                                          {service.cwd: (context.fleet, WORKER)}, set())

    assert owns("AGENTS.md") and owns(".agents/skills", "tree")
    assert owns(".agents/skills/example/resource.txt") and owns("bot.conf")
    assert not owns("AGENTS.md", "symlink") and not owns(".agents", "tree")
    assert not owns(".agents/unrelated") and not owns(".claude/skills", "tree")
    assert not owns("CLAUDE.md") and not owns(".mcp.json")
    assert owns(".codex/rules", "directory") and owns(".codex/rules/claudlobby.rules")
    assert not owns(".codex/rules", "tree") and not owns(".codex/rules/personal.rules")
    assert not owns(".codex/rules/claudlobby.rules", "symlink")
    assert owns(".codex", "directory") and owns(".codex/config.toml")
    assert not owns(".codex", "tree") and not owns(".codex/config.toml", "symlink")
    assert not owns(".codex/auth.json") and not owns(".codex/sessions/transcript.jsonl")
    context.fleet.bots[WORKER].agent_cli = "claude"
    assert owns("CLAUDE.md") and owns(".claude/skills", "tree")
    assert not owns("AGENTS.md") and not owns(".agents/skills", "tree")
    assert not owns(".codex/config.toml") and not owns(".codex/rules/claudlobby.rules")


def _published_worker(service, monkeypatch):
    paths = service.context.paths
    rules = service.cwd / ".codex/rules/claudlobby.rules"
    settings = service.cwd / ".codex/config.toml"
    original = paths.fleet_yaml.read_text()
    previous = config_staging.render_native_files(paths)[WORKER].files[rules][0]
    doc = yaml.safe_load(original)
    doc["fleet"]["bots"][WORKER]["tool_permissions"] = {"deny": ["Bash(claudlobby --json task admit *)"]}
    frozen = yaml.safe_dump(doc)
    paths.fleet_yaml.write_text(frozen)
    preview = config_staging.render_native_files(paths)[WORKER]
    assert "tool_permissions" not in preview.holds and "agent_cli" not in preview.holds
    assert preview.files[rules][0] == previous.replace(b'decision="allow"', b'decision="forbidden"', 1)
    snapshot = {
        "units": [{"scope": "bot", "working_directory": str(service.cwd), "fleet": "primary",
                   "bot": WORKER, "admission": {"unit": service.args.label}}],
        "fleets": {"primary": {"manifest": str(paths.fleet_yaml), "fleet": frozen, "projects": None}},
        "owned_outputs": [],
    }
    for path in (settings, rules):
        data, mode = preview.files[path]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        snapshot["owned_outputs"].append({"target": str(path), "state": {
            "kind": "file", "sha256": hashlib.sha256(data).hexdigest(), "mode": mode}})
    paths.fleet_yaml.write_text(original)  # subsequent authoring is not a publication
    monkeypatch.setattr(active_config, "read_current_config", lambda *a, **kw: snapshot)
    return rules, settings, previous, preview, snapshot


def test_withdrawal_uses_the_published_rules_and_frozen_manifest(service, monkeypatch, capsys):
    paths = service.context.paths
    rules, settings, previous, preview, snapshot = _published_worker(service, monkeypatch)

    def selected():
        return native_session._context(paths.package, paths.root, service.cwd, service.args.label)[0]

    context = selected()
    assert context.fleet.bots[WORKER].tool_permissions.deny == ["Bash(claudlobby --json task admit *)"]
    service.args.action = "launch"
    assert lifecycle.entry(context, service.args, SimpleNamespace(package=paths.package)) == 0
    assert capsys.readouterr().out.startswith("fresh\t")
    rules.write_bytes(previous)
    with pytest.raises(NativeSessionError, match="policy differs"):
        selected()
    rules.unlink()
    with pytest.raises(NativeSessionError, match="policy differs"):
        selected()
    rules.write_bytes(preview.files[rules][0])
    rules.chmod(preview.files[rules][1])
    settings.chmod(0o644)
    with pytest.raises(NativeSessionError, match="policy differs"):
        selected()
    settings.chmod(preview.files[settings][1])
    snapshot["owned_outputs"].pop()
    with pytest.raises(NativeSessionError, match="policy differs"):
        selected()


def test_private_composition_shares_launcher_and_only_owns_the_session_hook(service, monkeypatch):
    import plistlib

    files = lifecycle.render_session(service.context)
    label = service.args.label
    assert len(files) == 4
    conf, mode = files[service.cwd / "bot.conf"]
    assert mode == 0o600 and "export CLAUDLOBBY_AGENT_CLI=codex" in conf
    assert "CLAUDE_" not in conf and "TELEGRAM_" not in conf
    plist = plistlib.loads(files[service.cwd / f"{label}.plist"][0].encode())
    assert plist["Label"] == label and plist["WorkingDirectory"] == str(service.cwd)
    assert plist["ProgramArguments"][-1] == str(service.cwd)
    launcher = plist["ProgramArguments"][-2]
    assert launcher.endswith("/start-bot.sh") and launcher in files[service.cwd / f"{label}.service"][0]
    text, mode = files[service.home / "hooks.json"]
    assert mode == 0o600
    hook = json.loads(text)["hooks"]["SessionStart"][0]["hooks"][0]
    assert shlex.split(hook["command"])[-5:] == ["_native-session", "capture", str(service.cwd),
                                                  label, service.args.tmpdir]
    monkeypatch.setenv("CLAUDLOBBY_AGENT_CLI", "claude")
    with pytest.raises(NativeSessionError, match="provider"):
        service.run("launch")
    monkeypatch.setenv("CLAUDLOBBY_AGENT_CLI", "codex")
    (service.home / "hooks.json").write_text("{}")
    with pytest.raises(NativeSessionError, match="hook"):
        service.run("launch")


def test_ready_cannot_join_different_terminal_samples(service, monkeypatch):
    screens = iter((_terminal(str(uuid4())), _terminal(str(uuid4()))))
    monkeypatch.setattr(lifecycle, "_screen", lambda *_: next(screens))
    with pytest.raises(NativeSessionError, match="original session"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None


@pytest.mark.parametrize("service", [WORKER, "primary-manager"], indirect=True)
def test_terminal_guard_review_must_match_before_ready_and_resume(service, capsys, monkeypatch):
    event = _start(service)
    service.screen = _terminal(event["session_id"])
    config = service.home / "config.toml"
    complete = config.read_text()
    changed = _reviews(service.home, service.cwd, terminal_matcher="^mcp__codex_tui__list_threads$")
    config.write_text(changed)
    with pytest.raises(NativeSessionPending, match="PreToolUse"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None and config.read_text() == changed

    config.write_text(complete)
    assert service.run("confirm") == 0
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(event)))
    assert service.run("capture") == 0
    retained = native_session.read(service.cwd)
    capsys.readouterr()
    disabled = complete.replace(':pre_tool_use:0:0"]', ':pre_tool_use:0:0"]\nenabled = false')
    config.write_text(disabled)
    with pytest.raises(NativeSessionPending, match="PreToolUse"):
        service.run("launch")
    assert not capsys.readouterr().out and native_session.read(service.cwd) == retained
    config.write_text(complete)
    assert service.run("launch") == 0
    assert shlex.split(capsys.readouterr().out)[-2:] == ["resume", event["session_id"]]


def test_idle_prompt_before_input_hook_review_is_not_ready(service):
    service.screen = _terminal(str(uuid4()))
    config = service.home / "config.toml"
    complete = config.read_text()
    first, _, second = complete.rpartition("[hooks.state.")
    config.write_text(first)
    with pytest.raises(NativeSessionPending, match="UserPromptSubmit"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None
    assert config.read_text() == first
    config.write_text(complete)
    assert service.run("confirm") == 0
    receipt = native_session.read(service.cwd)
    config.write_text(first + "[hooks.state." + second + "enabled = false\n")
    with pytest.raises(NativeSessionPending, match="UserPromptSubmit"):
        service.run("confirm")
    assert native_session.read(service.cwd) == receipt


@pytest.mark.parametrize(("change", "error", "message"), [
    (lambda text: text.replace("trusted_hash", "old_hash", 1), NativeSessionPending, "SessionStart"),
    (lambda text: text.replace("sha256:", "sha256:" + "0" * 64 + '" #', 1), NativeSessionPending, "SessionStart"),
    (lambda text: text.replace(":0:0", ":0:1"), NativeSessionPending, "SessionStart"),
    (lambda text: text.replace("trusted", "untrusted", 1), NativeSessionPending, "project trust"),
    (lambda text: text.replace("[projects.", '[projects."other" #'), NativeSessionError, "cannot read"),
    (lambda text: "[features]\nhooks = false\n" + text, NativeSessionError, "disabled"),
    (lambda text: "[features]\ncodex_hooks = false\n" + text, NativeSessionError, "disabled"),
    (lambda text: 'projects = "private"\n', NativeSessionError, "invalid"),
])
def test_review_bound_to_this_bot_and_command(service, change, error, message):
    service.screen = _terminal(str(uuid4()))
    config = service.home / "config.toml"
    changed = change(config.read_text())
    config.write_text(changed)
    with pytest.raises(error, match=message) as result:
        service.run("confirm")
    assert "private" not in str(result.value)
    assert config.read_text() == changed and native_session.read(service.cwd) is None


def test_missing_or_redirected_review_and_changed_hook_hold_start(service):
    service.screen = _terminal(str(uuid4()))
    config = service.home / "config.toml"
    other = config.rename(service.home / "other.toml")
    with pytest.raises(NativeSessionPending, match="review"):
        service.run("confirm")
    config.symlink_to(other)
    with pytest.raises(NativeSessionError, match="redirected"):
        service.run("confirm")
    config.unlink()
    other.rename(config)
    hooks = service.home / "hooks.json"
    hooks.write_text(hooks.read_text().replace("plane-dispatch-in.sh", "other.sh"))
    with pytest.raises(NativeSessionError, match="differs"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None


def test_override_inserted_after_launch_cannot_mask_the_worker_instructions(service, capsys):
    assert service.run("launch") == 0
    capsys.readouterr()
    override = service.cwd / "AGENTS.override.md"
    override.write_text("operator notes")
    service.screen = _terminal(str(uuid4()))
    with pytest.raises(NativeSessionError, match="AGENTS.override.md"):
        service.run("confirm")
    assert native_session.read(service.cwd) is None
    assert override.read_text() == "operator notes"


@pytest.mark.parametrize("service", [WORKER, "primary-manager"], indirect=True)
@pytest.mark.parametrize("scope", ["home", "project"])
def test_selected_permissions_cannot_be_shadowed_at_launch_or_readiness(service, scope, capsys):
    assert service.run("launch") == 0
    capsys.readouterr()
    settings = service.home if scope == "home" else service.cwd / ".codex"
    settings.mkdir(exist_ok=True)
    config = settings / "config.toml"
    original = config.read_text() if config.exists() else ""
    selected = 'default_permissions = "operator-only"\n' + "".join(
        line for line in original.splitlines(keepends=True) if not line.startswith("default_permissions"))
    config.write_text(selected)
    service.screen = _terminal(str(uuid4()))
    for action in ("launch", "confirm"):
        with pytest.raises(NativeSessionError, match="override a selected permissions profile") as result:
            service.run(action)
        assert "operator-only" not in str(result.value)
        assert capsys.readouterr().out == ""
        assert config.read_text() == selected
        assert native_session.read(service.cwd) is None


@pytest.mark.parametrize("scope", ["home", "project"])
@pytest.mark.parametrize("legacy", ['sandbox_mode = "read-only"', 'sandbox_workspace_write = {}'])
def test_legacy_sandbox_cannot_displace_managed_profile(service, scope, legacy, capsys):
    settings = service.home if scope == "home" else service.cwd / ".codex"
    config = settings / "config.toml"
    selected = legacy + "\n" + config.read_text()
    config.write_text(selected)
    service.screen = _terminal(str(uuid4()))
    for action in ("launch", "confirm"):
        with pytest.raises(NativeSessionError, match="legacy sandbox"):
            service.run(action)
        assert capsys.readouterr().out == ""
        assert config.read_text() == selected
        assert native_session.read(service.cwd) is None


def test_unselected_profile_is_preserved(service, capsys):
    config = service.home / "config.toml"
    original = config.read_text() + '\n[permissions.unused.network]\nenabled = false\n'
    config.write_text(original)
    assert service.run("launch") == 0
    launch = shlex.split(capsys.readouterr().out)
    assert 'default_permissions="claudlobby_read_only"' in launch and "--sandbox" not in launch
    assert config.read_text() == original


@pytest.mark.parametrize("change", ["missing", "write", "network", "wrong-type", "collision"])
def test_managed_policy_must_match_at_launch_and_readiness(service, change, capsys):
    config = service.cwd / ".codex/config.toml"
    if change == "missing":
        config.unlink()
    elif change == "collision":
        with (service.home / "config.toml").open("a") as f:
            f.write("\n[permissions.claudlobby_read_only.network]\nenabled = true\n")
    else:
        previous = config.read_text()
        updated = (previous.replace('"read"', '"write"', 1) if change == "write"
                   else previous.replace("enabled = false", "enabled = " + ("0" if change == "wrong-type" else "true")))
        assert previous != updated
        config.write_text(updated)
    service.screen = _terminal(str(uuid4()))
    for action in ("launch", "confirm"):
        with pytest.raises(NativeSessionError, match="managed Codex"):
            service.run(action)
        assert capsys.readouterr().out == ""
        assert native_session.read(service.cwd) is None


@pytest.mark.parametrize("linux_profile", [True], indirect=True)
@pytest.mark.parametrize("name", [".agents", ".agents/skills", "tools"])
def test_linux_refuses_redirected_input_before_launch_or_ready(linux_profile, service, name, capsys):
    target = service.cwd / name
    target.parent.mkdir(exist_ok=True)
    target.symlink_to(service.home, target_is_directory=True)
    service.screen = _terminal(str(uuid4()))
    for action in ("launch", "confirm"):
        with pytest.raises(NativeSessionError, match="redirected"):
            service.run(action)
        assert capsys.readouterr().out == ""
        assert native_session.read(service.cwd) is None


def test_managed_restart_checkpoints_the_actual_codex_conversation(service, monkeypatch, capsys):
    """Use the ordinary restart owners. The worker has no Claude account or PID record."""
    from claudlobby import bot_operations

    adapter = SimpleNamespace(package=service.context.paths.package)
    cwd, label, tmpdir = service.cwd, service.args.label, service.args.tmpdir
    rules, _, previous, preview, _ = _published_worker(service, monkeypatch)
    event = _start(service)
    sid = event["session_id"]
    service.screen = _terminal(sid)
    service.run("confirm")
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(event)))
    service.run("capture")
    transcript = Path(event["transcript_path"])
    with transcript.open("a") as out:
        out.write('{"type":"event_msg","payload":{"type":"task_complete"}}\n')

    original = native_session.read(cwd)
    service.screen = _terminal(sid, body="pending input")
    with pytest.raises(native_session.NativeSessionBusy):
        native_session.checkpoint(cwd, label, tmpdir, adapter, operation_id="restart:worker")
    assert native_session.read(cwd) == original
    service.screen = _terminal(sid)
    proof = bot_operations.save_planned_checkpoint(cwd, label, tmpdir, adapter, operation_id="restart:worker")
    assert proof["operation_id"] == "restart:worker"
    assert proof["session"]["session_id"] == sid
    assert proof["transcript"]["size"] == transcript.stat().st_size
    native_session.verify_live(cwd, proof, adapter)
    with pytest.raises(NativeSessionError, match="replacement process"):
        bot_operations.retire_planned_checkpoint(cwd, proof)
    rules.write_bytes(previous)
    with pytest.raises(NativeSessionError, match="policy differs"):
        native_session.verify_live(cwd, proof, adapter)
    rules.write_bytes(preview.files[rules][0])
    service.screen = _terminal(str(uuid4()))
    with pytest.raises(NativeSessionError, match="original session"):
        native_session.verify_live(cwd, proof, adapter)
    service.screen = _terminal(sid)
    service.process = ("42:55", "Linux:99", 55)
    with pytest.raises(NativeSessionError, match="process"):
        native_session.verify_live(cwd, proof, adapter)
    bot_operations.verify_checkpoint_after_stop(cwd, proof)
    service.run("launch")
    assert shlex.split(capsys.readouterr().out)[-2:] == ["resume", sid]
    service.process = ("49:56", "Linux:12", 56)
    service.ancestors = [56]
    # Activation observes the committed worker from outside its unit. It
    # cannot claim a new generation, even if the conversation ID matches.
    with monkeypatch.context() as supervisor:
        supervisor.delenv("CLAUDLOBBY_AGENT_CLI")
        with pytest.raises(NativeSessionError, match="process"):
            service.run("confirm")
        for action in ("launch", "capture"):
            with pytest.raises(NativeSessionError, match="provider"):
                service.run(action)
    service.run("confirm")
    with monkeypatch.context() as supervisor:
        supervisor.delenv("CLAUDLOBBY_AGENT_CLI")
        receipt = native_session.read(cwd)
        assert service.run("confirm") == 0
        assert native_session.read(cwd) == receipt
        supervisor.setenv("CLAUDLOBBY_AGENT_CLI", "claude")
        with pytest.raises(NativeSessionError, match="provider"):
            service.run("confirm")
    with pytest.raises(NativeSessionPending):
        bot_operations.retire_planned_checkpoint(cwd, proof)
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(dict(event, source="resume"))))
    service.run("capture")
    bot_operations.retire_planned_checkpoint(cwd, proof)
    assert native_session.read(cwd)["session_id"] == sid


def test_only_live_first_launch_writer_can_recover_missed_hook(service, monkeypatch, tmp_path):
    from claudlobby import bot_operations

    adapter = SimpleNamespace(package=service.context.paths.package)
    cwd, label, tmpdir = service.cwd, service.args.label, service.args.tmpdir
    _published_worker(service, monkeypatch)
    event = _start(service)
    transcript = Path(event["transcript_path"])
    service.screen = _terminal(event["session_id"])
    service.run("confirm")
    original = native_session.read(cwd)
    proc = tmp_path / "proc"
    (proc / "55/fd").mkdir(parents=True)
    (proc / "55/fdinfo").mkdir()
    writer = proc / "55/fd/3"
    flags = proc / "55/fdinfo/3"
    monkeypatch.setattr(lifecycle, "_PROC", proc)
    monkeypatch.setattr(lifecycle, "sys", SimpleNamespace(platform="linux"))
    _, cli, helper = next(iter(lifecycle.QUALIFIED_WORKERS))
    monkeypatch.setattr(lifecycle, "QUALIFIED_WORKERS", frozenset({("linux", cli, helper)}))

    def save():
        return bot_operations.save_planned_checkpoint(cwd, label, tmpdir, adapter, operation_id="restart:worker")

    from claudlobby.bot_operations import BotLifecycleError

    # Matching files on disk alone, or open for reading, are not proof.
    with pytest.raises(BotLifecycleError, match="writer"):
        save()
    writer.symlink_to(transcript)
    flags.write_text("flags:\t0100000\n")
    with pytest.raises(BotLifecycleError, match="writer"):
        save()
    flags.write_text("flags:\t0102001\n")
    service.process = ("42:55", "Linux:12", 55)
    with pytest.raises(BotLifecycleError, match="process"):
        save()
    service.process = ("42:55", "Linux:11", 55)
    original_meta = transcript.read_text()
    transcript.write_text(original_meta.replace(str(cwd), str(tmp_path)))
    with pytest.raises(BotLifecycleError, match="original Codex transcript"):
        save()
    transcript.write_text(original_meta)
    assert native_session.read(cwd) == original
    proof = save()
    assert proof["session"]["session_id"] == original["session_id"]
    assert proof["session"]["transcript"] == str(transcript)
    assert not proof["session"]["pending"]
    native_session.verify_live(cwd, proof, adapter)
    # A pending resume already has evidence. Never replace it by adoption.
    service.process = ("49:56", "Linux:12", 56)
    service.run("confirm")
    with pytest.raises(BotLifecycleError, match="confirmed"):
        save()
    assert native_session.read(cwd)["pending"]


def test_resume_needs_a_stable_writer_on_the_original_transcript(tmp_path, monkeypatch):
    from dataclasses import replace

    bot = SimpleNamespace(home=tmp_path / "home", cwd=tmp_path / "work", model="fixture-model")
    event = _start(bot)
    path = Path(event["transcript_path"])
    image = native_session._image({"transcript": path})
    retained = lifecycle.Continuation(bot.home, bot.cwd, event["session_id"], path, image)
    pid = os.getpid()
    with path.open("rb"):
        assert not lifecycle._resumed_writer(pid, retained)
    with path.open("a") as writer:
        assert lifecycle._resumed_writer(pid, retained)
        wrong = replace(retained, checkpoint=dict(image, inode=image["inode"] + 1))
        if lifecycle.sys.platform == "darwin":
            assert not lifecycle._resumed_writer(pid, wrong)
            with path.open("a"):
                assert not lifecycle._resumed_writer(pid, retained)
        else:
            with pytest.raises(NativeSessionError, match="original Codex transcript"):
                lifecycle._resumed_writer(pid, wrong)
            with path.open("a"), pytest.raises(NativeSessionError, match="one live transcript writer"):
                lifecycle._resumed_writer(pid, retained)
        verify = lifecycle.Continuation.verify

        def close_after_check(self, home, cwd):
            verify(self, home, cwd)
            writer.close()

        monkeypatch.setattr(lifecycle.Continuation, "verify", close_after_check)
        reason = "writer changed" if lifecycle.sys.platform == "darwin" else "one live transcript writer"
        with pytest.raises(NativeSessionError, match=reason):
            lifecycle._resumed_writer(pid, retained)


def test_update_can_confirm_linux_resume_before_first_input(service, monkeypatch, tmp_path):
    from claudlobby import bot_operations

    _published_worker(service, monkeypatch)
    event = _start(service)
    service.screen = _terminal(event["session_id"])
    service.run("confirm")
    monkeypatch.setattr(lifecycle.sys, "stdin", io.StringIO(json.dumps(event)))
    service.run("capture")
    adapter = SimpleNamespace(package=service.context.paths.package)
    proof = bot_operations.save_planned_checkpoint(
        service.cwd, service.args.label, service.args.tmpdir, adapter, operation_id="update:test")
    original = native_session.read(service.cwd)
    transcript = Path(event["transcript_path"])
    proc = tmp_path / "proc"
    (proc / "56/fd").mkdir(parents=True)
    (proc / "56/fdinfo").mkdir()
    monkeypatch.setattr(lifecycle, "_PROC", proc)
    monkeypatch.setattr(lifecycle, "sys", SimpleNamespace(platform="linux"))
    _, cli, helper = next(iter(lifecycle.QUALIFIED_WORKERS))
    monkeypatch.setattr(lifecycle, "QUALIFIED_WORKERS", frozenset({("linux", cli, helper)}))
    service.process = ("49:56", "Linux:12", 56)
    service.ancestors = [56]
    writer = proc / "56/fd/4"
    (proc / "56/fdinfo/4").write_text("flags:\t02102002\n")
    other = transcript.with_name("copy-" + transcript.name)
    other.write_bytes(transcript.read_bytes())
    writer.symlink_to(other)
    with pytest.raises(NativeSessionError, match="writer"):
        service.run("confirm")
    assert native_session.read(service.cwd) == original
    writer.unlink()
    writer.symlink_to(transcript)
    with transcript.open("a") as stream:
        stream.write('{"type":"event_msg"}\n')
    service.run("confirm")
    bot_operations.retire_planned_checkpoint(service.cwd, proof)
    confirmed = native_session.read(service.cwd)
    assert confirmed == dict(original, process="49:56", provider_start="Linux:12")
    # The real hook can arrive on the first input. Validate it independently.
    monkeypatch.setattr(lifecycle, "sys", SimpleNamespace(
        platform="linux", stdin=io.StringIO(json.dumps(dict(event, source="resume", session_id=str(uuid4()))))))
    with pytest.raises(NativeSessionError, match="disagrees"):
        service.run("capture")
    assert native_session.read(service.cwd) == confirmed
    lifecycle.sys.stdin = io.StringIO(json.dumps(dict(event, source="resume")))
    assert service.run("capture") == 0
    assert native_session.read(service.cwd)["checkpoint"]["size"] == transcript.stat().st_size


def test_update_wait_uses_the_bound_codex_box_not_the_claude_verdict(service, monkeypatch):
    from claudlobby import update_operation
    from claudlobby.standalone.pane_process import SessionPane

    _published_worker(service, monkeypatch)
    event = _start(service)
    sid = event["session_id"]
    service.screen = _terminal(sid)
    service.run("confirm")
    pending = native_session.read(service.cwd)
    row = {"bot_binding": [str(service.cwd), service.args.label, service.args.tmpdir]}
    observed = SessionPane(55, 42, False)
    adapter = SimpleNamespace(package=service.context.paths.package, native_session=lambda *a, **kw: observed)
    monkeypatch.setattr(update_operation, "session_gone", lambda *args: False)
    assert update_operation._idle(row, "worker", adapter)
    observed = SessionPane(55, 42, True)
    for screen in (_terminal(sid, body="unsent"), _terminal(sid, status="Working (esc to interrupt)"), "Trust?"):
        service.screen = screen
        assert not update_operation._idle(row, "worker", adapter)
    service.screen = _terminal(str(uuid4()))
    with pytest.raises(NativeSessionError, match="original session"):
        update_operation._idle(row, "worker", adapter)
    service.screen = _terminal(sid)
    observed = SessionPane(56, 49, True)
    with pytest.raises(NativeSessionError, match="retained service"):
        update_operation._idle(row, "worker", adapter)
    assert native_session.read(service.cwd) == pending
