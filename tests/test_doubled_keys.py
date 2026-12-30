"""A key that stands twice in one table of a team's files is named: YAML itself says nothing of it."""
from __future__ import annotations

import re
import shutil

import pytest
import yaml

from claudlobby import config, config_staging
from claudlobby.config import load_fleet, load_fleet_snapshot
from claudlobby.config_plan import PlanError
from claudlobby.loader import doubled_below
from claudlobby.validator import validate
from tests.conftest import make_paths
from tests.package_fixtures import source_package
from tests.test_config_staging import staging_case  # noqa: F401

SECRET = "made-up-value-that-is-never-printed"
LAST = ": only the last one counts"
ONE_LIST = (", but a table may have it once. Put the shared blocks into one list, from the last '<<' to the first: "
            "'<<: [*second, *first]'")
TEAM = """\
x-shared:
  first: &first {model: opus, effort: high, env: {A: "1"}}
  second: &second
    model: sonnet
    voice: calm
fleet:
  name: made-up
  manager: lead
  defaults:
    effort: low
  bots:
    lead:
      expertise: [orchestration]
      account: default
    worker:
      expertise: [software-engineering]
      account: default
"""


def _with(old, new):
    assert TEAM.count(old) == 1, old
    return TEAM.replace(old, new)


def _lead(*lines):
    """The team with ``lines`` first in the lead's table: they are lines 13, 14 and so on."""
    return _with("    lead:\n", "    lead:\n" + "".join(f"      {line}\n" for line in lines))


def _report(fleet_dir, team, projects=None):
    (fleet_dir / "fleet.yaml").write_text(team)
    if projects is not None:
        (fleet_dir / "projects.yaml").write_text(projects)
    fleet, _ = load_fleet(fleet_dir / "fleet.yaml")
    report = validate(fleet, make_paths(fleet_dir))
    doubled = [line for kind, line in report.categorized() if kind == "doubled-key"]
    assert not [line for line in (*report.errors, *report.warnings) if SECRET in line]
    return fleet, doubled, [line for line in report.errors if "stands" in line]


@pytest.mark.parametrize(("team", "said"), [
    (TEAM + "fleet:\n" + TEAM.partition("fleet:\n")[2], "'fleet' stands twice, in lines 6 and 18 of fleet.yaml"),
    (_with("  manager: lead\n", "  manager: lead\n  manager: lead\n"),
     "fleet: 'manager' stands twice, in lines 8 and 9 of fleet.yaml"),
    (_with("    effort: low\n", "    effort: low\n    model: opus\n    effort: high\n"),
     "fleet.defaults: 'effort' stands twice, in lines 10 and 12 of fleet.yaml"),
    (_lead(f"mission: {SECRET}", "role: lead", f"mission: {SECRET}"),
     "fleet.bots.lead: 'mission' stands twice, in lines 13 and 15 of fleet.yaml"),
    (_lead("role: lead", '"role": lead'), "fleet.bots.lead: 'role' stands twice, in lines 13 and 14 of fleet.yaml"),
    (_lead("role: lead", "role: lead", "role: lead"),
     "fleet.bots.lead: 'role' stands 3 times, in lines 13, 14 and 15 of fleet.yaml"),
    (_lead(f"env: {{MADE_UP: {SECRET}, OTHER: b, MADE_UP: c}}"),
     "fleet.bots.lead.env: 'MADE_UP' stands twice, in line 13 of fleet.yaml"),
    (_lead("hooks:", "  Stop:", "    - command: made-up", "      command: made-up"),
     "fleet.bots.lead.hooks.Stop: 'command' stands twice, in lines 15 and 16 of fleet.yaml"),
    (_with("    voice: calm\n", "    voice: calm\n    voice: calm\n"),
     "x-shared.second: 'voice' stands twice, in lines 5 and 6 of fleet.yaml"),
    (_lead(f"env: {{a b: {SECRET}, a b: c}}"),
     "fleet.bots.lead.env: 'a…' stands twice, in line 13 of fleet.yaml"),
    (_lead(f"env: {{' ': {SECRET}, ' ': c}}"),
     "fleet.bots.lead.env: a key that is not a name stands twice, in line 13 of fleet.yaml"),
], ids=["top", "team", "defaults", "bot", "quoted", "three", "one-line", "in-a-list", "shared-block", "cut", "no-name"])
def test_a_key_that_stands_twice_is_a_warning_with_its_place_and_lines(fleet_dir, team, said):
    _, doubled, errors = _report(fleet_dir, team)
    assert (doubled, errors) == ([said + LAST], [])


def test_projects_yaml_is_looked_at_too(fleet_dir):
    projects = "projects:\n  shop:\n    title: Shop\n    repos: [o/r]\n    title: Shop\n"
    fleet, doubled, _ = _report(fleet_dir, TEAM, projects)
    assert doubled == ["projects.shop: 'title' stands twice, in lines 3 and 5 of projects.yaml" + LAST]
    assert list(fleet.projects) == ["shop"]


@pytest.mark.parametrize(("lines", "said"), [
    (("<<: *first", "<<: *second"), "twice, in lines 13 and 14"),
    (("<<: *first", "role: lead", "<<: *second", "<<: *first"), "3 times, in lines 13, 15 and 16"),
    (("<<: [*first, *second]", "<<: *first"), "twice, in lines 13 and 14"),
])
def test_two_merges_in_one_table_are_an_error_that_says_what_to_write(fleet_dir, lines, said):
    _, doubled, errors = _report(fleet_dir, _lead(*lines))
    assert (doubled, errors) == ([], [f"fleet.bots.lead: '<<' stands {said} of fleet.yaml{ONE_LIST}"])


def test_the_list_that_the_error_names_takes_each_block_and_the_last_line_first(fleet_dir):
    fleet, doubled, errors = _report(fleet_dir, _lead("<<: [*second, *first]"))
    lead = fleet.bots["lead"]
    assert (doubled, errors) == ([], [])
    assert (lead.model, lead.voice, lead.effort, lead.env) == ("sonnet", "calm", "high", {"A": "1"})


@pytest.mark.parametrize("team", [
    TEAM,  # `expertise` and `account` stand in two bots
    _lead("<<: *first", "model: haiku"),  # its own key wins over a shared one
    _with("    worker:\n", "    worker:\n      <<: *first\n").replace("    lead:\n", "    lead:\n      <<: *first\n"),
    _lead("env: {1: a, '1': b}"),  # a number and a text
], ids=["two-tables", "own-over-shared", "one-anchor-often", "number-and-text"])
def test_what_stands_once_in_its_table_is_not_named(fleet_dir, team):
    _, doubled, errors = _report(fleet_dir, team)
    assert (doubled, errors) == ([], [])


def test_a_doubled_key_of_a_block_that_many_use_is_named_once(fleet_dir):
    team = _with("    voice: calm\n", "    voice: calm\n    voice: calm\n")
    team = team.replace("      account: default\n", "      <<: *second\n      account: default\n")
    _, doubled, _ = _report(fleet_dir, team)
    assert len(doubled) == 1


def test_a_table_that_holds_itself_ends_the_look():
    assert doubled_below(yaml.compose("a: &a {b: *a, c: [*a], c: 1}"))[0].lines == (1, 1)


def test_a_key_that_is_a_list_ends_in_the_parsers_own_refusal(fleet_dir):
    assert [found.above for found in doubled_below(yaml.compose("a: {? [b] : {c: 1, c: 2}}"))] == [("a", "")]
    with pytest.raises(yaml.YAMLError, match="found unhashable key"):
        _report(fleet_dir, _lead("env: {? [A] : {B: 1, B: 2}}"))


def _plain(path, content):
    """The team as the parser alone gives it."""
    return config._fleet_document(path, yaml.safe_load(content), lambda: {})


@pytest.mark.parametrize("team", [TEAM, _lead("<<: *first"), _lead("role: worker", "role: lead")])
def test_the_team_is_the_one_that_the_parser_gives(fleet_dir, team):
    path = fleet_dir / "fleet.yaml"
    path.write_text(team)
    plain, defaults = _plain(path, team)
    for fleet, merged in (load_fleet(path), load_fleet_snapshot(path, team.encode(), None)):
        assert merged == defaults
        fleet.doubled_keys = ()
        assert fleet == plain


def test_every_example_team_is_read_as_before_and_has_no_doubled_key():
    package = source_package()
    teams = sorted((package.seeds / "examples/teams").glob("*/fleet.yaml"))
    assert teams
    for path in teams:
        fleet, defaults = load_fleet_snapshot(path, path.read_bytes(), None)
        assert (fleet, defaults) == _plain(path, path.read_bytes())
        assert (fleet.doubled_keys, fleet.doubled_merges) == ((), ())


def test_a_mistake_in_projects_yaml_still_names_its_file(fleet_dir):
    (fleet_dir / "fleet.yaml").write_text(TEAM)
    (fleet_dir / "projects.yaml").write_text("projects: [\n")
    with pytest.raises(yaml.YAMLError) as refused:
        load_fleet(fleet_dir / "fleet.yaml")
    assert refused.value.problem_mark.name == str(fleet_dir / "projects.yaml")


def _render(case):
    plan = config_staging.render_git_configuration([case.paths], revision=case.paths.package.source_revision)
    shutil.rmtree(plan.directory)


def test_an_update_goes_on_with_a_doubled_key_and_stops_at_a_doubled_merge(staging_case):  # noqa: F811
    manifest = staging_case.paths.fleet_yaml
    text = manifest.read_text()
    assert text.startswith("fleet:\n")
    name = f"  name: {yaml.safe_load(text)['fleet']['name']}\n"
    manifest.write_text(text.replace("fleet:\n", "fleet:\n" + name, 1))
    _render(staging_case)
    manifest.write_text("x: [&a {}, &b {}]\n" + text.replace("fleet:\n", "fleet:\n  <<: *a\n  <<: *b\n", 1))
    said = f"invalid fleet configuration: fleet: '<<' stands twice, in lines 3 and 4 of fleet.yaml{ONE_LIST}"
    with pytest.raises(PlanError, match=re.escape(said)):
        _render(staging_case)
