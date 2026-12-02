"""Run the source-scoped viewer context contract in the normal test suite."""
from pathlib import Path
import shutil
import subprocess

import pytest
from tests.conftest import constructed_env


def test_viewer_attribution_node_contract():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the viewer attribution contract")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("plane_viewer_attribution.test.mjs"))],
        capture_output=True, text=True, timeout=30, env=constructed_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
