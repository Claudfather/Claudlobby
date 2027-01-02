"""Private startup reads the configured bot and one exact native conversation."""

from dataclasses import replace
import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from claudlobby import agent_cli, codex_permissions, config
from claudlobby.native_session import NativeSessionError, NativeSessionPending
from tests.test_codex_terminal import _screen
from tests.test_fleet_equipment import _manifest, equipped, staging_case  # noqa: F401


WORKER = "primary-worker"


def _project(root, cwd):
    (cwd / ".codex").mkdir()
    (cwd / ".codex/config.toml").write_text(
        'default_permissions = "claudlobby_read_only"\napproval_policy = "never"\n'
        + codex_permissions.render(root, cwd) + "\n")


@pytest.fixture
def worker(equipped, tmp_path):  # noqa: F811
    _manifest(equipped, default="codex", manager="claude")
    path = equipped.paths.fleet_yaml
    doc = yaml.safe_load(path.read_text())
    doc["fleet"]["defaults"].update(model="fixture-model", effort="high")
    doc["fleet"]["bots"][doc["fleet"]["manager"]]["remote_control"] = False
    del doc["fleet"]["bots"][WORKER]["tool_permissions"]
    path.write_text(yaml.safe_dump(doc))
    fleet, _ = config.load_fleet(path)
    cwd = tmp_path.resolve() / "worker root"
    (cwd / "data").mkdir(parents=True)
    (cwd / "AGENTS.md").write_text("Inspect a sample.")
    homes = tmp_path.resolve() / "homes"
    (homes / WORKER).mkdir(parents=True, mode=0o700)
    _project(cwd.parent, cwd)
    return fleet, cwd, homes


def _plan(worker, resume=None, bot_id=WORKER):
    fleet, cwd, homes = worker
    cli = agent_cli.for_bot(fleet.bots[bot_id])
    return cli.session_startup(fleet, bot_id, root=cwd.parent, cwd=cwd, homes=homes, resume=resume)


def _terminal(sid, **kwargs):
    return _screen(**kwargs).replace("example default · work", f"{sid} · fixture-model high")


def _start(plan):
    sid = str(uuid4())
    log = plan.home / "sessions" / "example" / f"rollout-example-{sid}.jsonl"
    log.parent.mkdir(parents=True)
    meta = {"id": sid, "session_id": sid, "source": "cli", "cwd": str(plan.cwd)}
    log.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
    return {"hook_event_name": "SessionStart", "source": "startup", "model": plan.model,
            "session_id": sid, "transcript_path": str(log), "cwd": str(plan.cwd)}


@pytest.mark.parametrize("scope", ["home", "project"])
def test_connector_free_launch_rejects_retained_servers_without_rewriting_settings(worker, scope):
    _, cwd, homes = worker
    settings = (homes / WORKER if scope == "home" else cwd / ".codex") / "config.toml"
    with settings.open("a") as stream:
        stream.write('[mcp_servers.retired]\ncommand = "unused"\n')
    before = settings.read_bytes()
    with pytest.raises(NativeSessionError, match="unexpected MCP server"):
        _plan(worker)
    assert settings.read_bytes() == before


def test_launch_translates_inherited_settings_without_writing_trust(worker):
    fleet, cwd, homes = worker
    settings = homes / WORKER / "config.toml"
    settings.write_text("# operator settings\n")
    plan = _plan(worker)
    assert plan.cwd == cwd and plan.env == {"CODEX_HOME": str(homes / WORKER)}
    assert plan.args == ("--no-daemon", "--no-alt-screen", "--strict-config",
                         "-c", codex_permissions.launch_args(cwd.parent, cwd)[1],
                         "-c", 'default_permissions="claudlobby_read_only"', "--ask-for-approval", "never",
                         "-c", "project_root_markers=[]",
                         "-c", 'tui.status_line=["session-id","model-with-reasoning"]',
                         "--model", "fixture-model", "-c", 'model_reasoning_effort="high"')
    assert settings.read_text() == "# operator settings\n"
    assert list(settings.parent.iterdir()) == [settings]
    with pytest.raises(ValueError, match="no private"):
        _plan(worker, bot_id=fleet.manager)


def test_coordinator_uses_its_own_home_and_cannot_resume_the_worker(worker):
    fleet, cwd, homes = worker
    manager = fleet.bots[fleet.manager]
    manager.agent_cli = "codex"
    root = cwd.parent / fleet.manager
    (root / "data").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Coordinate the team.")
    (homes / fleet.manager).mkdir(mode=0o700)
    _project(root.parent, root)
    scope = (fleet, root, homes)
    first = _plan(worker)
    event = _start(first)
    original = first.confirm(event["session_id"], event)
    plan = _plan(scope, bot_id=fleet.manager)
    assert plan.home == homes / fleet.manager and plan.cwd == root
    assert plan.args[:4] == first.args[:4] and plan.args[5:] == first.args[5:]
    assert str(root) in plan.args[4] and str(cwd) not in plan.args[4]
    assert str(cwd) in first.args[4] and str(root) not in first.args[4]
    with pytest.raises(NativeSessionError, match="belong"):
        _plan(scope, original, bot_id=fleet.manager)
    manager.remote_control = True
    with pytest.raises(ValueError, match="unsupported settings"):
        _plan(scope, bot_id=fleet.manager)


@pytest.mark.parametrize("field,value", [
    ("channels", ["sample"]), ("connectors", [config.ConnectorEntry("sample")]),
    ("extra_flags", ["--other"]), ("dangerously_skip_permissions", True),
    ("account", "another"), ("env", {"CODEX_HOME": "override"}),
    ("tool_permissions", config.ToolPermissionsConfig(deny=["Write"])),
    ("tool_permissions", config.ToolPermissionsConfig(allow=["Bash(claudlobby --json task admit *)"])),
    ("tool_permissions", config.ToolPermissionsConfig(deny=["Bash(claudlobby --json assignment *)"])),
    ("tool_permissions", config.ToolPermissionsConfig(deny=["Bash(claudlobby --json task admit --title x)"])),
    ("sandbox", config.SandboxConfig(enabled=False)), ("effort", None),
])
def test_private_worker_rejects_unsupported_settings(worker, field, value):
    setattr(worker[0].bots[WORKER], field, value)
    with pytest.raises(ValueError):
        _plan(worker)


def test_only_the_idle_footer_identifies_the_terminal(worker):
    plan = _plan(worker)
    sid = str(uuid4())
    earlier = _terminal(str(uuid4()))
    assert plan.terminal_id(earlier + _terminal(sid)) == sid
    for screen in (_terminal(sid, body="draft"), _terminal(sid, status="esc to interrupt"),
                   "Review hooks", "Trust this workspace?", _terminal(sid, status="Starting session…")):
        with pytest.raises(NativeSessionPending):
            plan.terminal_id(screen)
    for screen in (_terminal("bad-id"), _terminal(sid).replace(" high", " low"),
                   _terminal(sid).replace("fixture-model", "other"), earlier + _screen()):
        with pytest.raises(NativeSessionError):
            plan.terminal_id(screen)


def test_qualified_display_name_does_not_change_the_launch_model(worker):
    bot = worker[0].bots[WORKER]
    bot.model, bot.effort = "gpt-6.3-astra", "low"
    plan = _plan(worker)
    assert plan.args[plan.args.index("--model") + 1] == "gpt-6.3-astra"
    sid = str(uuid4())
    pane = _terminal(sid).replace("fixture-model high", "GPT-6.3-Astra low")
    assert plan.terminal_id(pane) == sid
    for changed in ("GPT-6.3-Astra high", "GPT-6.3-Sol low", "GPT-6.3-Astra-preview low"):
        with pytest.raises(NativeSessionError):
            plan.terminal_id(pane.replace("GPT-6.3-Astra low", changed))


def test_resume_requires_terminal_hook_and_original_transcript_to_agree(worker):
    first = _plan(worker)
    event = _start(first)
    sid = first.terminal_id(_terminal(event["session_id"]))
    receipt = first.confirm(sid, event)
    resumed = _plan(worker, receipt)
    assert resumed.args == (*first.args, "resume", sid)
    assert resumed.terminal_id(_terminal(sid)) == sid
    assert resumed.confirm(sid, dict(event, source="resume")) == receipt
    with pytest.raises(NativeSessionError):
        resumed.terminal_id(_terminal(str(uuid4())))
    with pytest.raises(NativeSessionError):
        resumed.confirm(sid, event)
    for key in event:
        with pytest.raises(NativeSessionError):
            first.confirm(sid, {**event, key: "different"})
    with pytest.raises(NativeSessionError):
        _plan(worker, "--last")
    for invalid in (replace(receipt, session_id=str(uuid4())),
                    replace(receipt, home=first.cwd), replace(receipt, cwd=first.home)):
        with pytest.raises(NativeSessionError):
            _plan(worker, invalid)
    receipt.transcript.unlink()
    with pytest.raises(NativeSessionError):
        _plan(worker, receipt)


def test_transcript_substitution_never_falls_back_to_fresh(worker):
    first = _plan(worker)
    event = _start(first)
    receipt = first.confirm(event["session_id"], event)
    log = receipt.transcript
    other = log.rename(first.cwd / "other")
    log.symlink_to(other)
    with pytest.raises(NativeSessionError):
        _plan(worker, receipt)
    log.unlink()
    log.write_text(other.read_text().replace(receipt.session_id, str(uuid4())))
    with pytest.raises(NativeSessionError):
        _plan(worker, receipt)
    (first.cwd / "data/.spawn").touch()
    with pytest.raises(NativeSessionError):
        _plan(worker)


def test_private_home_and_guidance_cannot_redirect(worker):
    _, cwd, homes = worker
    home = homes / WORKER
    home.chmod(0o755)
    with pytest.raises(NativeSessionError):
        _plan(worker)
    home.chmod(0o700)
    moved = home.rename(homes / "other")
    home.symlink_to(moved)
    with pytest.raises(NativeSessionError):
        _plan(worker)
    home.unlink()
    moved.rename(home)
    guide = cwd / "AGENTS.md"
    moved = guide.rename(cwd / "other")
    guide.symlink_to(moved)
    with pytest.raises(NativeSessionError):
        _plan(worker)


def test_continuation_accepts_append_but_refuses_replacement_or_forgotten_id(worker):
    launch = _plan(worker)
    event = _start(launch)
    sid = event["session_id"]
    original = launch.confirm(sid, event)
    with pytest.raises(NativeSessionError):
        _plan(worker)
    log = original.transcript
    with log.open("a") as out:
        out.write('{"type":"example"}\n')
    resumed = _plan(worker, original)
    updated = resumed.confirm(sid, dict(event, source="resume"))
    assert updated.checkpoint["size"] > original.checkpoint["size"]
    content = log.read_bytes()
    log.write_bytes(content.replace(b"example", b"changed"))
    with pytest.raises(NativeSessionError):
        _plan(worker, updated)
    log.rename(log.with_suffix(".old"))
    log.write_bytes(content)
    with pytest.raises(NativeSessionError):
        _plan(worker, original)


@pytest.mark.parametrize("field", ["id", "session_id", "cwd", "source"])
def test_foreign_transcript_header_cannot_create_a_receipt(worker, field):
    launch = _plan(worker)
    event = _start(launch)
    log = Path(event["transcript_path"])
    record = json.loads(log.read_text())
    record["payload"][field] = "other"
    log.write_text(json.dumps(record) + "\n")
    with pytest.raises(NativeSessionError):
        launch.confirm(event["session_id"], event)


@pytest.mark.parametrize("scope,name", [
    ("root", "AGENTS.override.md"),
    ("home", "AGENTS.override.md"),
    ("home", "AGENTS.md"),
])
def test_private_launcher_holds_competing_guidance_without_changing_it(worker, scope, name):
    _, cwd, homes = worker
    extra = (cwd if scope == "root" else homes / WORKER) / name
    extra.write_text("private instruction")
    with pytest.raises(NativeSessionError, match="unexpected") as result:
        _plan(worker)
    assert "private instruction" not in str(result.value)
    assert extra.read_text() == "private instruction"
    extra.unlink()
    extra.symlink_to(cwd / "missing")
    with pytest.raises(NativeSessionError, match="unexpected"):
        _plan(worker)


def test_startup_counts_guidance_bytes_in_the_bot_directory(worker):
    _, cwd, _ = worker
    (cwd.parent / ".git").mkdir()
    (cwd.parent / "AGENTS.md").write_text("outer guidance")
    target = cwd / "AGENTS.md"
    target.write_text("é" * 16384)
    assert "project_root_markers=[]" in _plan(worker).args
    for content in (target.read_bytes() + b"x", b"  \n", b"\xff"):
        target.write_bytes(content)
        with pytest.raises(NativeSessionError, match="guidance"):
            _plan(worker)


@pytest.mark.parametrize("linux", [False, True])
def test_early_profile_matches_project_without_loading_it(tmp_path, monkeypatch, linux):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    monkeypatch.setattr(codex_permissions, "_LINUX", linux)
    root = tmp_path.resolve() / 'the "data" root'
    cwd = root / "a.b" / "notes café"
    option, rules, select, name = codex_permissions.launch_args(root, cwd)
    assert option == select == "-c"
    assert tomllib.loads(name) == {"default_permissions": "claudlobby_read_only"}
    assert tomllib.loads(rules) == tomllib.loads(codex_permissions.render(root, cwd))
    profile = tomllib.loads(rules)["permissions"]["claudlobby_read_only"]
    assert profile["network"]["enabled"] is False
    assert "write" not in profile["filesystem"].values()
    binary = root.parent / 'provider "one"'
    binary.touch(mode=0o700)
    launched = codex_permissions.launch_args(root, cwd, binary=binary)
    actual = tomllib.loads(launched[1])["permissions"]["claudlobby_read_only"]
    if linux:
        assert actual["filesystem"].pop(str(binary)) == "read"
        assert str(root) not in actual["filesystem"] and str(cwd) not in actual["filesystem"]
    assert actual == profile


def test_linux_launch_rejects_a_directory_or_data_as_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_permissions, "_LINUX", True)
    root = tmp_path.resolve() / "data"
    root.mkdir()
    secret = root / ".env"
    secret.touch(mode=0o700)
    alias = root.parent / "codex"
    alias.symlink_to(secret)
    for target in (root.parent, secret, alias):
        with pytest.raises(NativeSessionError, match="outside the data root"):
            codex_permissions.launch_args(root, root / "worker", binary=target)
