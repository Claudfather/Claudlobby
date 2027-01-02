"""``bot add``: the plan a person approves, and what stops it (claudlobby/bot_add.py).

tests/test_add_team_or_bot.py has the job itself: it finishes, is killed, or is refused late.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import bot_add, git_update as updater
from claudlobby.activation_identity import ActivationRefusal
from claudlobby.command_result import CommandFailure
from claudlobby.commands.bot_add import bot_add as command
from claudlobby.git_update import read_update
from claudlobby.team_add import TeamAddRefused
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import DESIGNER, _bots, _config, _in_use, _state

FIRST = ["web-app/engineer", "web-app/lead", "web-app/reviewer"]


def _file(**changes):
    return yaml.safe_dump({key: value for key, value in {**DESIGNER, **changes}.items() if value is not None},
                          sort_keys=False).encode()


def _refused(code, call, *args):
    with pytest.raises(TeamAddRefused) as caught:
        call(*args)
    assert caught.value.code == code, (caught.value.code, str(caught.value))
    return str(caught.value)


def _command(case, tmp_path, monkeypatch, start=None, fleet="web-app", **changes):
    from claudlobby.standalone import resources
    source = tmp_path / "new-bot.yaml"
    source.write_bytes(_file(**changes))
    monkeypatch.setattr(resources, "get_resources", lambda **_: case.package(case.target))
    return command(SimpleNamespace(root=str(case.root), config=str(source), start=start, seed=False, fleet=fleet))


def _team_edit(case, edit):
    """The team's file changed by hand and made live by an ordinary update. Returns the version that installed."""
    path = case.root / "local/web-app/fleet.yaml"
    document = yaml.safe_load(path.read_bytes())
    edit(document["fleet"])
    path.write_bytes(yaml.safe_dump(document, sort_keys=False).encode())
    assert case.update(case.add_target())["phase"] == "done"
    return case.package(updater._head(case.installation))


def test_the_command_shows_every_setting_then_starts_that_plan(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    plan = _command(case, tmp_path, monkeypatch)
    assert plan.lines[0] == "Bot designer joins the team web-app and reports to lead. Its settings:"
    at = plan.lines.index("Every running bot on this computer finishes its step, stops and starts again:")
    assert yaml.safe_load("\n".join(plan.lines[1:at])) == {
        **{key: value for key, value in DESIGNER.items() if key != "name"}, "reports_to": "lead"}
    assert plan.lines[at + 1:at + 4] == tuple(f"  {name}" for name in FIRST)
    assert plan.lines[-1] == f"Nothing has started. To start it, add: --start {plan.data['review']}"
    assert _state(case) == before
    with pytest.raises(CommandFailure) as caught:
        _command(case, tmp_path, monkeypatch, start=plan.data["review"], model="opus")
    assert caught.value.data["reason"] == "plan_changed" and _state(case) == before
    started = _command(case, tmp_path, monkeypatch, start=plan.data["review"])
    assert started.lines[-1] == "Started. Follow it with host update status."
    assert case.run_job()["phase"] == "done" and len(_bots(case)) == 4


def test_the_lines_shown_for_a_missing_file_make_a_bot(tmp_path, monkeypatch):
    from claudlobby.commands._setup_parsers import BOT_FILE
    case = _in_use(tmp_path, monkeypatch)
    lines = re.findall("`([^`]+)`", BOT_FILE)
    plan = bot_add.plan_bot(case.package(case.target), "web-app", "\n".join(lines).encode())
    assert (plan["bot"], plan["lead"]) == ("designer", "lead") and len(lines) == 3


def test_bot_create_sends_a_running_team_to_bot_add(tmp_path, monkeypatch):
    """Written into the team's file instead, the bot would make every later update refuse."""
    from claudlobby import context
    from claudlobby.commands.scaffolding import cmd_new_bot
    from claudlobby.paths import Paths
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    paths = Paths(case.root, package=case.package(case.target), fleet_dir=case.root / "local/web-app")
    monkeypatch.setattr(context, "resolve_paths", lambda **_: paths)
    for dry_run in (False, True):
        args = SimpleNamespace(seed=False, json=False, interactive=False, voice=None, voice_text=None,
                               name="designer", expertise="local-project", dry_run=dry_run, yes=True,
                               fleet="web-app", root=str(case.root))
        with pytest.raises(CommandFailure, match="The team web-app already runs on this computer") as caught:
            cmd_new_bot(args)
        assert "--fleet web-app bot add --config FILE" in caught.value.error.hint
    assert _state(case) == before


def test_the_plan_names_a_stopped_bot_as_one_that_stays_so(tmp_path, monkeypatch):
    from claudlobby import team_add
    case = _in_use(tmp_path, monkeypatch)
    monkeypatch.setattr(team_add, "read_stop",
                        lambda bot_dir: {"by": "operator"} if Path(bot_dir).name == "engineer" else None)
    plan = _command(case, tmp_path, monkeypatch)
    assert (plan.data["restart"], plan.data["stopped"]) == (["web-app/lead", "web-app/reviewer"], ["web-app/engineer"])
    assert "  web-app/engineer" not in plan.lines
    assert "Stopped now, and stays stopped: web-app/engineer" in plan.lines


def test_the_command_needs_the_team(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    with pytest.raises(CommandFailure, match="--fleet TEAM"):
        _command(case, tmp_path, monkeypatch, fleet=None)
    with pytest.raises(CommandFailure, match="no team named other"):
        _command(case, tmp_path, monkeypatch, fleet="other")


@pytest.mark.parametrize("code,changes", [
    ("bot_taken", {"name": "engineer"}), ("bot_file", {"name": "Not A Name"}), ("bot_file", {"name": None}),
    ("bot_file", {"expertise": ["no-such-job"]}), ("bot_file", {"manages": ["engineer"]}),
    ("bot_file", {"permission_mode": "whatever"}), ("other_lead", {"reports_to": "engineer"}),
    # What the finished bot may do.
    ("permissions", {"permission_mode": "bypassPermissions"}),
    ("permissions", {"extra_flags": ["--dangerously-skip-permissions"]}),
    ("permissions", {"extra_flags": ["--permission-mode=bypassPermissions"]}),
    ("permissions", {"extra_flags": ["--settings other.json"]}),
    ("permissions", {"extra_flags": ["--plugin-dir plugins"]}),
    ("permissions", {"extra_flags": ["a first message"]}),
    ("permissions", {"model": "opus;touch"}), ("permissions", {"model": "$(touch)"}),
    ("permissions", {"hooks": {"SessionStart": [{"command": "true"}]}}),
    ("telegram", {"channels": ["plugin:telegram@claude-plugins-official"]}),
    ("telegram", {"telegram": {"handle": "designer"}}),
    ("permissions", {"tool_permissions": {"allow": ["Bash(*)"]}}),
    ("permissions", {"tool_permissions": {"allow": ["Bash"]}}),
])
def test_a_refused_bot_changes_nothing(tmp_path, monkeypatch, code, changes):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    _refused(code, bot_add.plan_bot, case.package(case.target), "web-app", _file(**changes))
    assert _state(case) == before


@pytest.mark.parametrize("defaults,said", [
    ({"permission_mode": None, "dangerously_skip_permissions": True}, "without the permission check"),
    ({"extra_flags": ["--agents other.json"]}, "a start option or value this command doesn't know"),
], ids=["no check", "unknown option"])
def test_the_teams_own_defaults_count_for_the_new_bot(tmp_path, monkeypatch, defaults, said):
    """The bot's file says nothing of them."""
    case = _in_use(tmp_path, monkeypatch)
    earlier = case.package(case.target)
    package = _team_edit(case, lambda team: team["defaults"].update(defaults))
    assert said in _refused("permissions", bot_add.plan_bot, package, "web-app", _file())
    # A command that began before that update finished says so in plain words.
    assert "If an update just finished, try again" in _refused("busy", bot_add.plan_bot, earlier, "web-app", _file())


def test_known_options_and_plain_values_pass():
    assert bot_add._permission_modes("--remote-control --permission-mode auto --model opus[1m] --effort high "
                                     "--verbose --fallback-model=claude-sonnet-5-5".split()) == ["auto"]
    for unknown in ("--model", "--model --verbose", "--verbose=x", "--model=", "--mcp-config x", "words"):
        with pytest.raises(ValueError):
            bot_add._permission_modes(unknown.split())


def test_nothing_of_an_earlier_bot_of_that_name_is_taken_over(tmp_path, monkeypatch):
    import sqlite3
    from claudlobby.plane.db import db_file
    case = _in_use(tmp_path, monkeypatch)
    package = case.package(case.target)
    folder = next(Path(unit["working_directory"]) for unit in _config(case)["units"]
                  if unit["scope"] == "bot").with_name("designer")
    folder.mkdir()
    assert str(folder) in _refused("folder_taken", bot_add.plan_bot, package, "web-app", _file())
    folder.rmdir()
    review = bot_add.plan_bot(package, "web-app", _file())["review"]
    connection = sqlite3.connect(db_file(case.root))
    with connection:
        connection.execute("INSERT INTO identity_registry (uid, kind, alias, provisional, first_seen, last_seen)"
                           " VALUES ('earlier', 'bot_instance', 'bot:web-app/designer', 0, '2026', '2026')")
    connection.close()
    before = _state(case)
    _refused("name_used", bot_add.plan_bot, package, "web-app", _file())
    _refused("name_used", bot_add.start_bot, package, "web-app", _file(), review)
    assert _state(case) == before


def test_a_job_that_allows_every_command_is_said(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    said = "Its job lets it run any command on this computer without asking."
    assert said not in _command(case, tmp_path, monkeypatch).lines
    plan = _command(case, tmp_path, monkeypatch, expertise=["software-engineering"])
    assert plan.data["every_command"] and said in plan.lines


def test_what_the_bot_may_do_is_checked_again_on_the_final_render(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    package, content = case.package(case.target), _file()
    review = bot_add.plan_bot(package, "web-app", content)["review"]
    before, record = _state(case), read_update(case.installation)
    real = bot_add._rendered_permissions
    monkeypatch.setattr(bot_add, "_rendered_permissions", lambda *args: {**real(*args), "allow": ["Bash(*)"]})
    _refused("plan_changed", bot_add.start_bot, package, "web-app", content, review)
    # The refusal closed its own record: the last update is the one on record, and nothing waits.
    after = read_update(case.installation)
    retirement = after.pop("render_retirement")
    proof = after.pop("retired_basis")
    assert proof["publication"] == record["candidate_config"]["fingerprint"]
    assert proof["request_id"] == record["request_id"]
    assert proof["render"] == retirement["fingerprint"] == record["config_fingerprint"]
    assert _state(case) == before and after == record
    assert updater.apply_or_continue(case.installation)["dispatch"] == "nothing_pending"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
def test_an_env_file_that_cannot_be_opened_is_named_and_is_no_change(tmp_path, monkeypatch):
    """Of a bot already here, which the start would stop and could not start again."""
    case = _in_use(tmp_path, monkeypatch)
    path = case.root / "local/web-app/runtime/bots/engineer/.env"
    path.write_text("EXAMPLE_API_KEY=made-up\n")
    review, before = _command(case, tmp_path, monkeypatch).data["review"], _state(case)
    path.chmod(0)
    for start in (None, review):
        with pytest.raises(CommandFailure, match=r"engineer/\.env cannot be opened \(Permission denied\).*"
                                                 "make it readable again$"):
            _command(case, tmp_path, monkeypatch, start=start)
    path.chmod(0o600)
    assert _state(case) == before


def test_a_bot_that_could_not_be_recorded_is_refused_and_names_the_file(tmp_path, monkeypatch):
    """At the plan, at the start and, for a line written after that look, by the update itself: each with
    the way on that is true for a bot, whose refused start leaves nothing to continue."""
    from tests.test_update_operation import _reads_the_levels
    case = _in_use(tmp_path, monkeypatch)
    _reads_the_levels(monkeypatch)
    package, content, path = case.package(case.target), _file(), case.root / "local/web-app/.env"
    review = bot_add.plan_bot(package, "web-app", content)["review"]
    before, record = _state(case), read_update(case.installation)
    path.write_text("export PLANE_EMIT_ENABLED=0\n")
    for call in ((bot_add.plan_bot, package, "web-app", content),
                 (bot_add.start_bot, package, "web-app", content, review)):
        said = _refused("recording_off", *call)
        assert said.startswith(f"PLANE_EMIT_ENABLED=0 in {path} opts fleet web-app out of the registry scan")
        assert said.endswith("; remove that line, then add the bot again.")
    with monkeypatch.context() as patch:
        patch.setattr(bot_add, "_recording_on", lambda *_args: None)
        with pytest.raises(ActivationRefusal, match="; remove that line, then add the bot again$"):
            bot_add.start_bot(package, "web-app", content, review)
    path.unlink()
    assert _state(case) == before and read_update(case.installation)["request_id"] == record["request_id"]
    bot_add.start_bot(package, "web-app", content, review)
    started = read_update(case.installation)
    assert started["phase"] == "quiesce" and case.dispatches[-1] == started["request_id"]


def test_an_edit_that_is_not_live_comes_first(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    package, content = case.package(case.target), _file()
    review = bot_add.plan_bot(package, "web-app", content)["review"]
    path = case.root / "local/web-app/fleet.yaml"
    path.write_bytes(path.read_bytes() + b"# a note\n")
    before = _state(case)
    said = _refused("unpublished_changes", bot_add.plan_bot, package, "web-app", content)
    assert said == "The team web-app changed and isn't live yet. Update this computer first, then try again."
    _refused("plan_changed", bot_add.start_bot, package, "web-app", content, review)
    assert _state(case) == before


ENTRY = {"expertise": ["x"], "mission": "Draw: the page\nthen stop #1", "reports_to": "lead"}


@pytest.mark.parametrize("name", ["designer", "no"])
@pytest.mark.parametrize("text", [
    "fleet:\n  manager: lead\n  teams:\n    all: {manager: lead, workers: [b]}\n  bots:\n"
    "    lead:\n      manages: [b]  # who\n    b: {expertise: [x]}\n  # after the bots\n  mission: hi\n",
    "fleet:\n  manager: lead\n  bots:\n    b:\n      expertise: [x]\n    lead:\n      manages:\n      - b",
    "# top\r\nfleet:\r\n  manager: lead\r\n  bots:\r\n    lead: {manages: []}\r\n",
], ids=["flow lists", "last in the file", "windows lines"])
def test_the_file_gains_only_the_bot(text, name):
    result = bot_add.splice_bot(text.encode(), name, ENTRY).decode()
    before, after = yaml.safe_load(text)["fleet"], yaml.safe_load(result)["fleet"]
    assert after["bots"].pop(name) == ENTRY
    assert after["bots"]["lead"]["manages"].pop() == name
    if "teams" in after:
        assert after["teams"]["all"]["workers"].pop() == name
    assert after == before
    assert all(line in result for line in text.splitlines() if "[" not in line)


@pytest.mark.parametrize("text", [
    "fleet: {manager: lead, bots: {lead: {}}}\n",
    "fleet:\n  manager: lead\n  shared: &names [b]\n  bots:\n    b: {}\n    lead: {manages: *names}\n",
], ids=["one line", "shared list"])
def test_a_file_it_cannot_add_to_plainly_is_refused(text):
    _refused("team_file_edited", bot_add.splice_bot, text.encode(), "designer", ENTRY)


_CODEX_WORKER = {
    "agent_cli": "codex", "model": "test-model", "effort": "high", "channels": [],
    "tool_permissions": {"deny": ["Bash(claudlobby --json task admit *)"]},
}


def test_codex_add_shows_inherited_limits_without_starting_or_approving(tmp_path, monkeypatch):
    case = _in_use(tmp_path, monkeypatch)
    before = _state(case)
    for start in (None, "0" * 64):
        with pytest.raises(CommandFailure) as error:
            _command(case, tmp_path, monkeypatch, start=start, **_CODEX_WORKER)
        assert error.value.data["reason"] == "runtime_held", str(error.value)
        assert "permission_mode" in str(error.value) and "tool_permissions" in str(error.value)
        assert "designer would report to lead" in str(error.value)
        assert "AGENTS.md exceeds 32768 bytes" in str(error.value)
        assert "--start" not in str(error.value) and "review" not in error.value.data
        assert _state(case) == before


def test_codex_add_refuses_an_orphaned_private_home(tmp_path, monkeypatch):
    from claudlobby.paths import Paths
    case = _in_use(tmp_path, monkeypatch)
    paths = Paths(case.root, package=case.package(case.target), fleet_dir=case.root / "local/web-app")
    home = paths.fleet_state / "codex/designer"
    home.mkdir(parents=True)
    before = _state(case)
    with pytest.raises(CommandFailure) as error:
        _command(case, tmp_path, monkeypatch, **_CODEX_WORKER)
    assert error.value.data["reason"] == "folder_taken"
    assert _state(case) == before and not list(home.iterdir())


def _claude_lead(tmp_path, monkeypatch):
    """An existing channel-less Claude team with no shared project access."""
    from tests.test_update_addition import _computer, _start
    case = _computer(tmp_path, monkeypatch)
    team = {"name": "web-app", "manager": "lead", "service_prefix": "com.example.web-app",
            "system_defaults": False, "plugins": {"include_defaults": False},
            "defaults": {"channels": [], "remote_control": False},
            "bots": {"lead": {"model": "sonnet", "permission_mode": "auto",
                              "expertise": ["local-project"], "manages": []}}}
    _start(case, files={str(case.root / "local/web-app/fleet.yaml"): yaml.safe_dump({"fleet": team}).encode()})
    assert case.run_job()["phase"] == "done"
    return case


def test_bot_add_binds_the_selected_package_hooks(tmp_path, monkeypatch):
    from claudlobby import codex_lifecycle
    from claudlobby.config_plan import RenderedConfiguration
    from tests.test_update_addition import _computer, _start

    case = _computer(tmp_path, monkeypatch)
    _worker_binary(case, monkeypatch)
    monkeypatch.setattr(codex_lifecycle, "QUALIFIED_COORDINATORS", codex_lifecycle.QUALIFIED_WORKERS)
    team = {
        "name": "web-app", "manager": "lead", "service_prefix": "com.example.web-app",
        "system_defaults": {"hooks": False, "guardrails": False, "protocols": False, "skills": False,
                            "resources": False, "timers": False, "observability": False},
        "plugins": {"include_defaults": False},
        "defaults": {"agent_cli": "codex", "channels": [], "remote_control": False,
                     "model": "test-model", "effort": "low"},
        "bots": {"lead": {"expertise": ["local-project"], "manages": ["helper"]},
                 "helper": {"expertise": ["local-project"], "reports_to": "lead"}},
    }
    _start(case, files={str(case.root / "local/web-app/fleet.yaml"): yaml.safe_dump({"fleet": team}).encode()})
    assert case.run_job()["phase"] == "done"
    before = _state(case)
    entry = dict(agent_cli="claude", permission_mode="acceptEdits", system_defaults={"hooks": True})
    with pytest.raises(CommandFailure) as error:
        _command(case, tmp_path, monkeypatch, hooks={"Stop": [{"command": "true"}]}, **entry)
    assert error.value.data["reason"] == "permissions"
    plan = _command(case, tmp_path, monkeypatch, **entry)
    assert _state(case) == before
    original = RenderedConfiguration.content

    def changed(self, change):
        data = original(self, change)
        if change.target.endswith("/designer/.claude/settings.local.json"):
            return data.replace(b"plane-dispatch-in.sh", b"changed.sh")
        return data

    with monkeypatch.context() as patch:
        patch.setattr(RenderedConfiguration, "content", changed)
        with pytest.raises(CommandFailure) as error:
            _command(case, tmp_path, monkeypatch, start=plan.data["review"], **entry)
        assert error.value.data["reason"] == "plan_changed"
    assert _state(case) == before
    _command(case, tmp_path, monkeypatch, start=plan.data["review"], **entry)
    assert case.run_job()["phase"] == "done"
    bots = case.root / "local/web-app/runtime/bots"
    assert (bots / "designer/.claude/settings.local.json").read_text().count("plane-dispatch-in.sh") == 1
    assert (bots / "designer/CLAUDE.md").is_file()
    assert not (bots / "designer/AGENTS.md").exists()
    for name in ("lead", "helper"):
        assert (bots / name / "AGENTS.md").is_file()
        assert not (bots / name / "CLAUDE.md").exists()
        assert not (bots / name / ".claude/settings.local.json").exists()
    published = yaml.safe_load(_config(case)["fleets"]["web-app"]["fleet"])["fleet"]
    assert published["bots"]["lead"]["manages"] == ["helper", "designer"]


def test_codex_add_reports_only_the_workers_task_commands(tmp_path, monkeypatch, capsys):
    from claudlobby.standalone import resources
    from claudlobby.__main__ import main

    case = _claude_lead(tmp_path, monkeypatch)
    before = _state(case)
    source = tmp_path / "worker.yaml"
    source.write_bytes(_file(**_CODEX_WORKER))
    monkeypatch.setattr(resources, "get_resources", lambda **_: case.package(case.target))
    capsys.readouterr()
    assert main(["--json", "--root", str(case.root), "--fleet", "web-app",
                 "bot", "add", "--config", str(source)]) == 4
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["reason"] == "runtime_held"
    message = result["error"]["message"]
    assert "#2149" in message and "permission_mode" not in message and "tool_permissions" not in message
    assert ("Allowed task command prefixes include assignment accept, assignment complete, "
            "message receipt, assignment show.") in message
    assert "Forbidden prefixes include task admit, task assign, assignment deliver." in message
    assert _state(case) == before


def _worker_binary(case, monkeypatch):
    import hashlib
    import sys

    from claudlobby import codex_lifecycle

    binary = case.installation.bin / "codex"
    binary.write_bytes(b"#!/bin/sh\nexit 97\n")
    binary.chmod(0o755)
    host = binary.with_name("codex-code-mode-host")
    host.write_bytes(b"#!/bin/sh\nexit 98\n")
    host.chmod(0o755)
    monkeypatch.setattr(codex_lifecycle, "QUALIFIED_WORKERS", frozenset({
        (sys.platform, hashlib.sha256(binary.read_bytes()).hexdigest(),
         hashlib.sha256(host.read_bytes()).hexdigest())}))
    return binary


def test_codex_add_checks_the_actual_frozen_policy_before_dispatch(tmp_path, monkeypatch):
    """Exercise the updater below admission, on Case's fake computer. No CLI or services run."""
    from claudlobby import agent_cli, codex_startup

    case = _claude_lead(tmp_path, monkeypatch)
    binary = _worker_binary(case, monkeypatch)
    original_binary = binary.read_bytes()
    before = _state(case)
    plan = _command(case, tmp_path, monkeypatch, **_CODEX_WORKER)
    assert plan.data["permissions"]["allow"] == [
        "assignment accept", "assignment complete", "message receipt", "assignment show"]
    assert plan.data["permissions"]["deny"] == ["task admit", "task assign", "assignment deliver"]
    assert "assignment accept, assignment complete" in "\n".join(plan.lines)
    assert plan.data["lead"] == "lead" and plan.data["restart"] == ["web-app/lead"]
    assert _state(case) == before

    binary.write_bytes(original_binary + b"# different build\n")
    with pytest.raises(CommandFailure) as error:
        _command(case, tmp_path, monkeypatch, start=plan.data["review"], **_CODEX_WORKER)
    assert error.value.data["reason"] == "runtime_held"
    binary.write_bytes(original_binary)
    assert _state(case) == before

    # Change the retained rules only on readback. The operator's review cannot cover this render.
    from claudlobby.config_plan import RenderedConfiguration
    original = RenderedConfiguration.content

    def widened(self, change):
        data = original(self, change)
        return data.replace(b'"forbidden"', b'"allow"') if change.target.endswith(".rules") else data

    with monkeypatch.context() as patch:
        patch.setattr(RenderedConfiguration, "content", widened)
        with pytest.raises(CommandFailure) as error:
            _command(case, tmp_path, monkeypatch, start=plan.data["review"], **_CODEX_WORKER)
        assert error.value.data["reason"] == "permissions", str(error.value)
        assert _state(case) == before

    _command(case, tmp_path, monkeypatch, start=plan.data["review"], **_CODEX_WORKER)
    assert case.run_job()["phase"] == "done"
    fleet = yaml.safe_load(_config(case)["fleets"]["web-app"]["fleet"])["fleet"]
    assert fleet["bots"]["lead"]["manages"] == ["designer"]
    assert fleet["bots"]["designer"]["reports_to"] == "lead"
    bots = case.root / "local/web-app/runtime/bots"
    assert (bots / "lead/CLAUDE.md").is_file()
    assert (bots / "designer/AGENTS.md").is_file()
    assert not (bots / "designer/.claude/settings.local.json").exists()
    assert not (bots / "designer/CLAUDE.md").exists()
    assert not (bots / "lead/AGENTS.md").exists()
    assert (bots / "designer/.agents/skills/fleet-ops/command-reference.md").is_file()
    assert (bots / "designer/.codex/config.toml").is_file()
    assert "CLAUDLOBBY_AGENT_CLI=codex" in (bots / "designer/bot.conf").read_text()
    home = bots.parent / "codex/designer"
    assert (home / "hooks.json").is_file()
    assert home.stat().st_mode & 0o777 == 0o700
    assert not (home / "config.toml").exists()  # no automatic trust or sign-in
    codex_startup.require_instructions(agent_cli.for_cli("codex"), bots / "designer", home)
