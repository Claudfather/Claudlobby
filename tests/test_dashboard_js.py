"""Run the dashboard's JavaScript tests, one case for each tests/*.test.mjs file.

A test that a file registers only when a Python test hands it a fixture does not
run here; that Python test runs it.
"""
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.conftest import constructed_env

# Listed at collection, so a new file needs no other line. An empty list is a
# collection error, never a skip.
FILES = sorted(Path(__file__).parent.glob('*.test.mjs'))
assert FILES, 'no tests/*.test.mjs files found'


@pytest.mark.parametrize('path', FILES, ids=lambda path: path.name)
def test_dashboard_js_file(path):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is unavailable')
    result = subprocess.run([node, '--test', str(path)], env=constructed_env(),
                            capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
