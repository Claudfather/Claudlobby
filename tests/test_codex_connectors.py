"""Exercise shipped fragments without starting a remote service or loading a credential."""

from pathlib import Path
import subprocess

import pytest
import yaml

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from claudlobby import codex_config
from claudlobby.config import BotConfig, ConnectorEntry
from claudlobby.paths import Paths
from tests.conftest import constructed_env
from tests.package_fixtures import source_package


@pytest.mark.parametrize("fragment", [
    p for p in sorted((Path(__file__).parents[1] / "library/connectors").glob("*/connector.yaml"))
    if "server" in yaml.safe_load(p.read_text())
], ids=lambda p: p.parent.name)
def test_shipped_mcp_files_are_accounted_for(fragment, tmp_path):
    name = fragment.parent.name
    doc = yaml.safe_load(fragment.read_text())["server"]
    paths = Paths(root=tmp_path, package=source_package())
    bot = BotConfig("reviewer", "reviewer", [], agent_cli="codex", connectors=[ConnectorEntry(name)])
    tools = [name for group in doc["tools"].values() for name in group]
    policy = {"allow": [f"mcp__{name}__{tools[0]}"]}
    if name == "posthog":
        # The remote shim wants an authorization header on its command line.
        with pytest.raises(ValueError, match="argument"):
            codex_config._settings(bot, paths, policy, [])
        return
    if name == "sentry":
        # Dropping the organization or the inspect filter would widen access.
        assert "${SENTRY_ORG}?access=inspect" in doc["url"]
        with pytest.raises(ValueError, match="Codex connector sentry .*fixed HTTPS"):
            codex_config._settings(bot, paths, policy, [])
        return
    cfg = tomllib.loads(codex_config._settings(bot, paths, policy, []))
    server = cfg["mcp_servers"][name]
    assert server["enabled_tools"] == [tools[0]]
    assert set(server["disabled_tools"]) == set(tools[1:])
    if "url" in doc:
        assert server["url"] == doc["url"]
        assert server["bearer_token_env_var"] == "LINEAR_API_KEY"
        return
    launch = [server["command"], *server["args"]]
    assert str(paths.package.runtime_native / "connector-launch.py") in launch
    assert name in launch
    if name == "github-app":
        assert set(doc["keys"]) <= set(server["env_vars"])
        assert "GITHUB_PAT" not in server["env_vars"]
    for key, value in doc.get("env", {}).items():
        if "$" not in value:
            assert server["env"][key] == value


def test_argument_expansion_preserves_one_word_and_fails_closed(tmp_path):
    server = {"command": "/bin/echo", "args": ["two words", "${PORT}", "done"]}
    with pytest.raises(ValueError, match="argument"):
        codex_config._transport(server, tmp_path)
    table = codex_config._transport(server, tmp_path, public_args={"PORT"})
    assert "PORT" in table["env_vars"]
    argv = [table["command"], *table["args"]]
    missing = subprocess.run(argv, env=constructed_env(), text=True, capture_output=True, timeout=5)
    assert missing.returncode != 0 and not missing.stdout
    marker = "1234; echo unexpected"
    assert subprocess.check_output(argv, env=constructed_env(PORT=marker), timeout=5,
                                   text=True) == f"two words {marker} done\n"
