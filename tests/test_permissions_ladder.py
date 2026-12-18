"""#3070 checks the ladder's local settings. Provider decisions still need the rehearsal."""

import hashlib
import json
import subprocess

import pytest
import yaml

from claudlobby.composer import compose_bot
from claudlobby.config import load_fleet
from claudlobby.paths import Paths
from tests.conftest import constructed_env
from tests.package_fixtures import git_package


pytestmark = pytest.mark.harness


def _digest(rule):
    return hashlib.sha256(rule.encode()).hexdigest()


@pytest.mark.parametrize(
    "placement, bare_bash, deny_read, deny_writes",
    [
        pytest.param("worker", False, False, True, id="C1-no-path-deny"),
        pytest.param("worker", False, True, True, id="B0-baseline"),
        pytest.param("worker", True, True, True, id="C2-bare-bash"),
        pytest.param("worker", False, True, False, id="C7-no-tool-denies"),
        pytest.param("peer", True, False, True, id="D0-no-path-deny"),
        pytest.param("peer", True, True, True, id="D1-peer-path-deny"),
        pytest.param("peer", False, True, True, id="D2-no-bare-bash"),
    ],
)
def test_composed_worker_permissions(tmp_path, test_cli, placement, bare_bash, deny_read, deny_writes):
    root = tmp_path / "canary"
    root.mkdir()
    paths = Paths(root=root, package=git_package(root))
    workspace = paths.bot_runtime("worker") if placement == "worker" else tmp_path / "peer"
    read_rule = f"Read(/{workspace}/target/**)"
    writes = ["Write", "Edit", "NotebookEdit"]
    allow = ["Bash(cat *)"] + (["Bash"] if bare_bash else [])
    deny = ([read_rule] if deny_read else []) + (writes if deny_writes else [])
    # This expertise contributes scoped grants and no write denies of its own.
    worker = {"expertise": ["ai-platform-reviewer"], "tool_permissions": {"allow": allow, "deny": deny}}
    manifest = {
        "name": "ladder", "manager": "manager", "service_prefix": "com.example.ladder",
        "plugins": {"include_defaults": False}, "defaults": {"channels": [], "mcp": []},
        "bots": {"manager": {"expertise": ["orchestration"]}, "worker": worker},
    }
    paths.fleet_yaml.write_text(yaml.safe_dump({"fleet": manifest}))
    fleet, _ = load_fleet(paths.fleet_yaml)
    compose_bot(fleet.bots["worker"], fleet, paths, boot_delay_s=0, cascade={})

    # Capabilities reads the actual settings, including denies. Runtime validation
    # recomposes grants and also rejects the rehearsal's intentionally empty plugin list.
    run = subprocess.run(
        [test_cli, "--root", root, "--json", "bot", "capabilities", "worker"],
        env=constructed_env(), capture_output=True, text=True,
    )
    assert run.returncode == 0, (run.stdout, run.stderr)
    result = json.loads(run.stdout)
    assert result["ok"] is True
    permissions = result["data"]["bot"]["permissions"]
    assert permissions["enforcement"] == "unknown"
    composed = permissions["composed"]
    assert composed["state"] == "present"
    findings = {(row["kind"], row["rule"]["sha256"]) for row in composed["provenance_findings"]}
    assert findings == {("unsourced_grant", _digest(rule)) for rule in allow}

    # Compare exact rules. Bare Edit can disappear while Edit on a sibling stays.
    sibling = paths.bot_runtime("manager")
    controls = [f"Read(/{sibling}/**)", f"Edit(/{sibling}/**)"]
    expected = {"allow": [*allow, "Read", "Grep"], "deny": [*deny, *controls], "ask": []}
    tracked = {_digest(rule): rule for rule in ["Bash", read_rule, *writes, *expected["allow"], *controls]}
    for kind, rules in expected.items():
        actual = {row["sha256"] for row in composed[kind]}
        assert {tracked[key] for key in actual & tracked.keys()} == set(rules), kind
