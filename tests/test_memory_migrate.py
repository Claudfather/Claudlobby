"""The memory converter previews without creating destination state."""

from argparse import Namespace
import json
import subprocess
import sys

import pytest

from claudlobby.commands import memory_migrate
from claudlobby.config import BotConfig, FleetConfig
from claudlobby.paths import Paths
from tests.conftest import constructed_env
from tests.package_fixtures import source_package


def test_memory_preview_then_explicit_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / ".claude" / "projects" / "project-bot" / "memory"
    source.mkdir(parents=True)
    (source / "MEMORY.md").write_text("remember this")
    fleet = FleetConfig(name="test", service_prefix="com.test", manager="bot",
                        bots={"bot": BotConfig(bot_id="bot", name="bot", expertise=["software-engineering"])})
    paths = Paths(root=tmp_path / "root", package=source_package())
    monkeypatch.setattr(memory_migrate, "_resolve_paths", lambda args: paths)
    monkeypatch.setattr(memory_migrate, "_load_fleet_or_exit", lambda selected: (fleet, {}))
    args = Namespace(map=None, force=False, apply=False)
    destination = paths.bot_runtime("bot") / "memory" / "MEMORY.md"

    assert memory_migrate.cmd_memory_migrate(args) == 0
    assert not destination.exists()
    args.apply = True
    assert memory_migrate.cmd_memory_migrate(args) == 0
    assert destination.read_text() == "remember this"


@pytest.mark.parametrize("malformed", [
    "/synthetic/private-project",
    ":/synthetic/private-project",
    "  :/synthetic/private-project",
    "/synthetic/private-project:",
    "/synthetic/private-project:  ",
])
def test_cli_rejects_malformed_map_before_copy(tmp_path, malformed):
    root = tmp_path / "root"
    root.mkdir()
    (root / "fleet.yaml").write_text(
        "fleet:\n  name: test\n  service_prefix: com.test\n  manager: bot\n"
        "  bots: {bot: {name: bot, expertise: [software-engineering]}}\n"
    )
    source = tmp_path / ".claude" / "projects" / "legacy-project" / "memory"
    source.mkdir(parents=True)
    (source / "MEMORY.md").write_text("synthetic memory")
    destination = root / "runtime" / "bots" / "bot" / "memory"
    argv = [sys.executable, "-m", "claudlobby", "--root", str(root), "--json",
            "migration", "memory", "--apply", "--map", "legacy-project:bot"]
    env = constructed_env(HOME=tmp_path)
    failed = subprocess.run([*argv, malformed], env=env, capture_output=True,
                            text=True, timeout=15)

    assert failed.returncode == 2, failed.stderr
    result = json.loads(failed.stdout)
    assert result["command"] == "migration.memory"
    assert result["error"]["code"] == "invalid_argument"
    assert result["data"] == {"mode": "apply", "converter": "memory",
                              "backup_path": None, "diagnostics": [], "failure_count": 0}
    assert "--map expects source-pattern:bot-name" in result["error"]["message"]
    assert "/synthetic/private-project" not in failed.stdout + failed.stderr
    assert "Traceback" not in failed.stderr
    assert not destination.exists()

    success = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=15)
    assert success.returncode == 0, success.stdout + success.stderr
    assert (destination / "MEMORY.md").read_text() == "synthetic memory"
