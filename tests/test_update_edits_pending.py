"""`host update apply` tells edits that it counted from a team file that it could not read.

The website's setup script reads that exit status (tests/test_host_install.py).
"""

from __future__ import annotations

import pytest

from claudlobby import git_update as updater
from claudlobby.git_update import read_update
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_git_update import update  # noqa: F401
from tests.test_update_addition import _boots_again, _computer
from tests.test_update_apply_stays import _host_update
from tests.test_update_operation import _reads_the_levels, _recorded_source


@pytest.mark.parametrize("found, status", [("an edit", updater.EDITS_PENDING_EXIT), ("no file to read", 6)])
def test_apply_ends_with_its_own_status_only_for_edits_that_it_counted(tmp_path, monkeypatch, capsys, found, status):
    case = _computer(tmp_path, monkeypatch, owner="on")
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    later, _ = _recorded_source(case, tmp_path)
    before, runs, installed = read_update(case.installation), list(case.dispatches), updater._head(case.installation)
    team = case.root / "local/web-app"
    if found == "an edit":
        team.joinpath("fleet.yaml").write_bytes(team.joinpath("fleet.yaml").read_bytes() + b"\n# not in use yet\n")
    else:
        team.joinpath("fleet.yaml").unlink()
        team.joinpath("fleet.yaml").mkdir()
    code, out, err = _host_update(monkeypatch, capsys, case, "apply", later, tty=False)
    assert (code, out) == (status, ""), err
    assert "claudlobby config apply for edits" in err
    assert read_update(case.installation) == before and case.dispatches == runs
    assert updater._head(case.installation) == installed
