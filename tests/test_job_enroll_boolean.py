"""A team's timed job is switched on only by a real true (#4149).

`enroll` was asked only whether it is empty, so a quoted "false" switched on a job that is off by default, and the
unit list was judged the same way and agreed.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import config_staging
from claudlobby.active_config import _fingerprint, snapshot_from_plan
from claudlobby.commands.core import cmd_generate
from claudlobby.config import load_fleet
from claudlobby.config_plan import PlanError
from claudlobby.config_units import _compare_staged_git_units
from claudlobby.validator import validate
from tests.test_config_staging import _changes, _files, _tree, _units, staging_case  # noqa: F401

OFF, ON = "weekly-worker-restart", "keepalive"  # a job that is off unless a team switches it on, and one that is on
LEFT_OUT = object()
NOT_BOOLEANS = [
    pytest.param("true", "a text", id="quoted-true"),
    pytest.param("false", "a text", id="quoted-false"),
    pytest.param("private-sentinel", "a text", id="other-text"),
    pytest.param(1, "a number", id="one"),
    pytest.param(0, "a number", id="zero"),
    pytest.param(None, "nothing", id="null"),
    pytest.param([False], "a list of 1", id="list"),
]


def _declared(text, job, value):
    """The team file `text` with `value` as the job's `enroll`, or with the job named and the line left out."""
    document = yaml.safe_load(text)
    document["fleet"]["system_defaults"]["timers"] = True
    document["fleet"]["defaults"]["jobs"] = {job: {} if value is LEFT_OUT else {"enroll": value}}
    return yaml.safe_dump(document, sort_keys=False)


def _declare(case, job, value):
    manifest = case.paths.fleet_yaml
    manifest.write_text(_declared(manifest.read_text(), job, value))


def _said(case, job, kind):
    return (f"{case.paths.fleet_yaml}: defaults.jobs.{job}.enroll must be true or false, got {kind}; write true or "
            "false without quotes, or leave the line out for the job's own default")


def _render(case, paths):
    return config_staging.render_git_configuration([paths], revision=paths.package.source_revision)


def _published(case):
    """The configuration as a computer keeps it once it is live, and the paths of a later version of the package."""
    first = _render(case, case.paths)
    current = snapshot_from_plan(first, case.package.installation, first.revision)
    shutil.rmtree(first.directory)  # one pending render at a time, as in test_config_staging
    return current, replace(case.paths, package=replace(case.package, source_revision="b" * 40))


def _compared(case, current, plan, platform):
    return _compare_staged_git_units(current, plan, platform, installation=case.package.installation,
                                     current_fingerprint=current["fingerprint"], render_fingerprint=plan.fingerprint)


@pytest.mark.parametrize("value,kind", NOT_BOOLEANS)
def test_the_check_refuses_it_and_the_team_is_still_read(staging_case, value, kind):
    _declare(staging_case, OFF, value)
    fleet, merged = load_fleet(staging_case.paths.fleet_yaml)  # reading is behind nearly every command
    assert merged["jobs"][OFF]["enroll"] == value
    errors = validate(fleet, staging_case.paths).errors
    assert errors == [_said(staging_case, OFF, kind)]
    assert "private-sentinel" not in errors[0]


def test_the_check_names_every_such_line_also_where_the_default_jobs_are_off(staging_case):
    manifest = staging_case.paths.fleet_yaml
    document = yaml.safe_load(manifest.read_text())
    document["fleet"]["system_defaults"]["timers"] = False
    document["fleet"]["defaults"]["jobs"] = {OFF: {"enroll": "false"}, ON: {"enroll": "true"}}
    manifest.write_text(yaml.safe_dump(document, sort_keys=False))
    fleet, _ = load_fleet(manifest)
    assert validate(fleet, staging_case.paths).errors == [_said(staging_case, job, "a text") for job in (OFF, ON)]


@pytest.mark.parametrize("value,kind", NOT_BOOLEANS)
def test_generate_and_an_update_render_write_nothing_for_such_a_line(staging_case, monkeypatch, value, kind):
    _declare(staging_case, OFF, value)
    said = _said(staging_case, OFF, kind)
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)  # generate loads the fixture's .env into the process
    monkeypatch.setattr("claudlobby.commands.core._resolve_paths", lambda _args: staging_case.paths)
    before = _tree(staging_case.root)
    assert cmd_generate(SimpleNamespace(bot=None, strict=False)) == 1
    assert _tree(staging_case.root) == before
    with pytest.raises(PlanError, match=re.escape(f"invalid fleet configuration: {said}")):
        _render(staging_case, staging_case.paths)
    assert _tree(staging_case.root) == before


@pytest.mark.parametrize("value", [LEFT_OUT, True, False], ids=["left-out", "true", "false"])
@pytest.mark.parametrize("job", [OFF, ON])
def test_the_sleeping_jobs_and_the_unit_list_agree(staging_case, job, value):
    _declare(staging_case, job, value)
    enrolled = job == ON if value is LEFT_OUT else value
    current, later = _published(staging_case)
    plan = _render(staging_case, later)
    timers = staging_case.paths.runtime_fleet / "timers"
    asleep = _files(plan, _changes(plan)[timers])["DORMANT"].decode().split()
    assert (f"com.primary.{job}" in asleep) is not enrolled
    for platform in ("Linux", "Darwin"):
        rows = [item for _declaration, item in _units(staging_case, plan, platform)
                if Path(item["source"]).stem == f"com.primary.{job}"]
        assert rows and all(row["enroll"] is enrolled for row in rows)
        assert _compared(staging_case, current, plan, platform) == "same"


@pytest.mark.parametrize("value,kind", NOT_BOOLEANS)
def test_the_unit_comparison_calls_such_a_published_line_unknown(staging_case, value, kind):
    # A computer that runs with such a line has the job on or off by whether the value is empty.
    _declare(staging_case, OFF, bool(value))
    current, later = _published(staging_case)
    plan = _render(staging_case, later)
    declaration = current["fleets"]["primary"]["fleet"]
    for written, verdict in ((bool(value), "same"), (value, "unknown")):
        current["fleets"]["primary"]["fleet"] = _declared(declaration, OFF, written)
        current["fingerprint"] = _fingerprint(current)
        assert _compared(staging_case, current, plan, "Linux") == verdict
