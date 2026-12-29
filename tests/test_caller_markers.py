"""The caller marker lists have one home, and each copy kept elsewhere matches it.

This reads the source. A tuple, list or set naming three or more of a bot session's four names is a
copy. A dict is not one: it sets the names for a child process, as the composer does. Shell scripts
are not read; tests/test_owner_guide_preinstall.py compares the one in the owner guide.
"""
import ast
from pathlib import Path

import pytest

from claudlobby.caller_markers import ANY_FLEET_SETTING, BOT_OR_TIMER, BOT_SESSION, carries

ROOT = Path(__file__).resolve().parents[1]
HOME = "claudlobby/caller_markers.py"
#: The files that keep a copy, each with its copies in source order. Prefer an import to a new row.
COPIES = {
    # Other open work is changing this file. Import the home once that lands, and drop the row.
    "claudlobby/commands/host_owner.py": [ANY_FLEET_SETTING],
    # As above.
    "claudlobby/commands/operator_context.py": [BOT_SESSION],
    # As above.
    "claudlobby/operation_context.py": [BOT_OR_TIMER],
    # As above.
    "claudlobby/host_update_operations.py": [
        (*BOT_SESSION, "FLEET_NAME", "CLAUDLOBBY_FLEET", "FLEET_ROOT", "CLAUDLOBBY_UPDATE_SCHEDULED")],
    # The updater still runs when the application cannot be imported.
    "claudlobby/git_update.py": [BOT_SESSION, BOT_OR_TIMER],
    # The canary harness runs outside the installed package.
    "harness/fleet-canary/assignment.py": [(*BOT_OR_TIMER, "CLAUDLOBBY_NATIVE_ADMITTED")],
}


def _copies(source):
    """The names in each copy in `source`, in source order."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            names = {item.value for item in node.elts if isinstance(item, ast.Constant)}
            if len(names & set(BOT_SESSION)) >= 3:
                found.append((node.lineno, names))
    return [names for _, names in sorted(found, key=lambda row: row[0])]


@pytest.mark.every_push(reason="it reads the whole package, so no changed file names it")
def test_each_copy_matches_the_home_and_no_other_file_keeps_one():
    found = {}
    for folder in ("claudlobby", "harness"):
        for path in (ROOT / folder).rglob("*.py"):
            if copies := _copies(path.read_text(encoding="utf-8")):
                found[path.relative_to(ROOT).as_posix()] = copies
    assert found.pop(HOME) == [set(BOT_SESSION)]
    assert found == {path: [set(names) for names in copies] for path, copies in COPIES.items()}


@pytest.mark.parametrize("source,copies", [
    ('("BOT_ID", "BOT_DIR", "BOT_SERVICE")', 1),
    ('["BOT_NAME", "BOT_DIR", "BOT_SERVICE", "OTHER"]', 1),
    ('{"BOT_ID", "BOT_NAME", "BOT_DIR"}', 1),
    ('{"BOT_ID": 1, "BOT_NAME": 2, "BOT_DIR": 3}', 0),
    ('("BOT_ID", "BOT_NAME", "FLEET_ROOT")', 0),
    ('(*BOT_SESSION, "CLAUDLOBBY_FLEET")', 0),
])
def test_what_counts_as_a_copy(source, copies):
    assert len(_copies(source)) == copies


def test_a_name_counts_even_with_an_empty_value(monkeypatch):
    for name in ANY_FLEET_SETTING:
        monkeypatch.delenv(name, raising=False)
    assert not carries(ANY_FLEET_SETTING)
    monkeypatch.setenv("BOT_ID", "")
    assert carries(BOT_SESSION)
    assert not carries(BOT_SESSION, {}), "the environment it is given, never this process's own"
