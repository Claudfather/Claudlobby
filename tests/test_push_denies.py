"""Every bot's deny list refuses a push to `main` or `master` and a forced push before it runs (#3577, #887).

The rules stand in the headers of the guardrails `no-push-main` and `no-destructive-git`. The checks here hold
spellings against the list the compositor writes, as Claude Code's documentation says a Bash rule matches: a `*`
is any text, spaces included, and a ` *` at the end also matches the bare command, but only when it is the rule's
only wildcard. No command is run.
"""
from pathlib import Path
import re

import pytest

from claudlobby.commands._setup_parsers import TEMPLATES
from claudlobby.composer import compose_settings_local
from claudlobby.config import load_fleet
from claudlobby.paths import Paths
from tests.package_fixtures import git_package

TEAMS = Path(__file__).resolve().parents[1] / "examples/teams"
#: The three ways a bot names the repository of a push.
FRONTS = ("git push", "git -C ../app push", "git -c push.default=current push")
TO_MAIN = (
    "origin main", "origin master", "-u origin main", "origin feature main", "origin main --tags",
    "origin HEAD:main", "origin HEAD:master", "origin HEAD:master --no-verify", "origin :main", "origin --delete main",
    "origin refs/heads/main", "origin HEAD:refs/heads/master", "origin HEAD:refs/heads/main --tags",
)
FORCED = (
    "--force", "--force origin feature", "origin feature --force", "-f", "-f origin feature", "origin feature -f",
    "--force-with-lease", "--force-with-lease=feature:1a2b3c origin feature", "origin feature --force-with-lease",
    "--mirror", "--mirror backup", "origin +feature", "origin +HEAD:feature",
)
ALLOWED = (
    "", "origin", "origin feature", "-u origin feature", "origin HEAD", "origin feat/main", "origin main-old",
    "origin main:feature", "origin HEAD:feature", "origin v1.2.0", "origin --tags", "origin --delete feature",
    "origin :feature", "--follow-tags", "origin feature --follow-tags",
)
OTHER = (
    'git commit -m "never git push --force origin main"', "git log origin/main", "git fetch origin main",
    "git merge origin/main", "git -C ../app fetch origin main",
)


def _matches(rule: str, command: str) -> bool:
    pattern = rule[len("Bash("):-1]
    if re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), command, re.DOTALL):
        return True
    return pattern.endswith(" *") and pattern.count("*") == 1 and command == pattern[:-2]


def _refused(deny: list[str], command: str) -> bool:
    return any(_matches(rule, command) for rule in deny if rule.startswith("Bash("))


def _team(tmp_path: Path, name: str):
    fleet, _defaults = load_fleet(TEAMS / name / "fleet.yaml")
    return fleet, Paths(root=tmp_path, fleet_dir=tmp_path, package=git_package(tmp_path))


def _deny(fleet, paths, bot_id: str) -> list[str]:
    return compose_settings_local(fleet.bots[bot_id], fleet, paths)["permissions"]["deny"]


def _said(front: str, rest: str) -> str:
    return f"{front} {rest}".rstrip()


def test_the_matcher_reads_a_rule_as_claude_code_does():
    assert _matches("Bash(git * main)", "git checkout main")
    assert not _matches("Bash(git * main)", "git checkout main-old")
    assert _matches("Bash(ls *)", "ls -la") and _matches("Bash(ls *)", "ls") and not _matches("Bash(ls *)", "lsof")
    assert not _matches("Bash(* --help *)", "npm --help"), "a second wildcard ends the bare match"


@pytest.mark.parametrize("role", ["manager", "worker"])
def test_a_push_to_main_and_a_forced_push_are_refused_and_every_other_push_is_not(tmp_path, role):
    fleet, paths = _team(tmp_path, "product-engineering")
    bot_id = fleet.manager if role == "manager" else next(name for name in fleet.bots if name != fleet.manager)
    deny = _deny(fleet, paths, bot_id)
    passed = [command for front in FRONTS for rest in TO_MAIN + FORCED for end in ("", " 2>&1")
              if not _refused(deny, command := _said(front, rest) + end)]
    assert passed == []
    stopped = [command for front in FRONTS for rest in ALLOWED for end in ("", " 2>&1")
               if _refused(deny, command := _said(front, rest) + end)]
    assert stopped + [command for command in OTHER if _refused(deny, command)] == []


def test_behind_a_folder_a_text_that_names_such_a_push_is_refused_too(tmp_path):
    """What permissions-model.md says of these rules, with the way out it names."""
    fleet, paths = _team(tmp_path, "product-engineering")
    deny = _deny(fleet, paths, fleet.manager)
    assert _refused(deny, 'git -C ../app commit -m "never push --force"')
    assert not _refused(deny, "git -C ../app commit -F message.txt")


@pytest.mark.parametrize("team", TEMPLATES)
def test_every_bot_of_a_ready_made_team_has_both_groups(tmp_path, team):
    fleet, paths = _team(tmp_path, team)
    for bot_id in fleet.bots:
        deny = _deny(fleet, paths, bot_id)
        for front in FRONTS:
            assert _refused(deny, f"{front} origin main") and _refused(deny, f"{front} origin master"), (bot_id, front)
            assert _refused(deny, f"{front} --force origin feature"), (bot_id, front)
            assert not _refused(deny, f"{front} -u origin feature"), (bot_id, front)


def test_a_team_takes_a_block_away_with_a_page_of_its_own(tmp_path):
    fleet, paths = _team(tmp_path, "product-engineering")
    page = paths.overlay_library / "guardrails/no-push-main.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\ntitle: Pushes\n---\n\n# Pushes\n\nThis repository has only `main`: push there.\n")
    for bot_id in fleet.bots:
        deny = _deny(fleet, paths, bot_id)
        assert not _refused(deny, "git push origin main")
        assert _refused(deny, "git push --force origin main"), "the other page still stands"
