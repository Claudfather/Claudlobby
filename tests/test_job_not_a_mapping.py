"""A team's timed job that is written as no mapping is named, not crashed on.

``defaults.jobs.<job>`` holds the job's settings. Written as ``true``, a text or a list, it ended ``config validate``
in an internal error, or passed it and broke ``generate`` and the update, and none of them said which line.
"""

from __future__ import annotations

import datetime
import re
import shutil
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import config_staging, switches
from claudlobby.commands.core import cmd_generate
from claudlobby.config import load_fleet
from claudlobby.config_plan import PlanError
from claudlobby.validator import validate
from tests.test_config_staging import _tree, staging_case  # noqa: F401

# A job that is off by default, one that is on, one only a manager with workers gets, and one of the team's own.
JOBS = ["weekly-worker-restart", "keepalive", "manager-checkin", "my-own-job"]
# The job names the switch report takes from a team's file, besides the composer.
SWITCH_JOBS = ["manager-checkin", "weekly-worker-restart", "task-recheck", "session-export", "claude-update"]
WRITTEN = [
    pytest.param(True, "true", id="true"),
    pytest.param(False, "false", id="false"),
    pytest.param(0, "a number", id="number"),
    pytest.param("private-sentinel", "a text", id="text"),
    pytest.param("", "an empty text", id="empty-text"),
    pytest.param(["private-sentinel"], "a list of 1", id="list"),
    pytest.param([], "an empty list", id="empty-list"),
    pytest.param(datetime.date(2026, 1, 2), "a date", id="date"),
]
NOTHING = pytest.param(None, "nothing", id="nothing")
SOME = [WRITTEN[0], WRITTEN[3], WRITTEN[5]]  # true, a text, a list
DEFAULTS_OFF = [pytest.param({"timers": False}, id="timers-off"), pytest.param(False, id="all-defaults-off")]


def _declare(case, jobs, *, defaults=None, alone=False):
    """The team file with `jobs` under defaults.jobs, and its default jobs on unless `defaults` says otherwise."""
    manifest = case.paths.fleet_yaml
    document = yaml.safe_load(manifest.read_text())
    fleet = document["fleet"]
    if defaults is False:
        fleet["system_defaults"] = False
    else:
        fleet["system_defaults"].update({"timers": True, **(defaults or {})})
    fleet["defaults"]["jobs"] = jobs
    if alone:  # a manager with no workers
        fleet["bots"].pop("primary-worker")
    manifest.write_text(yaml.safe_dump(document, sort_keys=False))


def _said(case, job, kind):
    return (f"{case.paths.fleet_yaml}: defaults.jobs.{job} must be a mapping of the job's settings, got {kind}; "
            "write them as lines under its name, such as enroll: true, or leave the job out for its default")


def _report(case):
    fleet, _ = load_fleet(case.paths.fleet_yaml)  # reading is behind nearly every command
    return validate(fleet, case.paths)


def _render(case):
    plan = config_staging.render_git_configuration([case.paths], revision=case.paths.package.source_revision)
    shutil.rmtree(plan.directory)  # one pending render at a time, as in test_config_staging


def _generate(case, monkeypatch):
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)  # generate loads the fixture's .env into the process
    monkeypatch.setattr("claudlobby.commands.core._resolve_paths", lambda _args: case.paths)
    return cmd_generate(SimpleNamespace(bot=None, strict=False))


@pytest.mark.parametrize("value,kind", [*WRITTEN, NOTHING])
@pytest.mark.parametrize("job", JOBS)
def test_the_check_names_the_job_and_never_the_value(staging_case, job, value, kind):
    _declare(staging_case, {job: value})
    errors = _report(staging_case).errors
    assert errors == [_said(staging_case, job, kind)]
    assert "private-sentinel" not in errors[0]


def test_the_other_findings_of_the_file_are_still_named(staging_case):
    _declare(staging_case, {"weekly-worker-restart": True, "keepalive": {"enroll": "false"},
                            "manager-checkin": ["private-sentinel"]})
    manifest = staging_case.paths.fleet_yaml
    document = yaml.safe_load(manifest.read_text())
    document["fleet"]["bots"]["primary-worker"]["voice"] = "no-such-voice"
    manifest.write_text(yaml.safe_dump(document, sort_keys=False))
    report = _report(staging_case)
    assert sorted(report.errors) == sorted([
        _said(staging_case, "weekly-worker-restart", "true"),
        _said(staging_case, "manager-checkin", "a list of 1"),
        f"{manifest}: defaults.jobs.keepalive.enroll must be true or false, got a text; write true or false without "
        "quotes, or leave the line out for the job's own default",
    ])
    assert "voice-missing" in report.warning_categories


@pytest.mark.parametrize("alone", [False, True], ids=["with-workers", "manager-only"])
def test_no_warning_guesses_whether_such_a_check_in_is_armed(staging_case, alone):
    _declare(staging_case, {"manager-checkin": True}, defaults={"protocols": True}, alone=alone)
    report = _report(staging_case)
    assert report.errors == [_said(staging_case, "manager-checkin", "true")]
    assert not {"job-inert", "job-unarmed"} & set(report.warning_categories)


@pytest.mark.parametrize("value,kind", [WRITTEN[0], WRITTEN[3], NOTHING])
@pytest.mark.parametrize("job", JOBS)
def test_generate_and_an_update_render_write_nothing_for_it(staging_case, monkeypatch, job, value, kind):
    _declare(staging_case, {job: value})
    said = _said(staging_case, job, kind)
    before = _tree(staging_case.root)
    assert _generate(staging_case, monkeypatch) == 1
    assert _tree(staging_case.root) == before
    with pytest.raises(PlanError, match=re.escape(f"invalid fleet configuration: {said}")):
        _render(staging_case)
    assert _tree(staging_case.root) == before


@pytest.mark.parametrize("defaults", DEFAULTS_OFF)
@pytest.mark.parametrize("value,kind", SOME)
@pytest.mark.parametrize("job", ["keepalive", "weekly-worker-restart", "my-own-job"])
def test_a_written_value_is_refused_also_where_the_default_jobs_are_off(staging_case, job, value, kind, defaults):
    _declare(staging_case, {job: value}, defaults=defaults)
    assert _report(staging_case).errors == [_said(staging_case, job, kind)]


@pytest.mark.parametrize("defaults", DEFAULTS_OFF)
@pytest.mark.parametrize("job", JOBS)
def test_an_empty_line_is_only_warned_about_where_the_default_jobs_are_off(staging_case, monkeypatch, job, defaults):
    # Nothing reads it there, so the team generates and updates today and still does.
    _declare(staging_case, {job: None}, defaults=defaults)
    report = _report(staging_case)
    assert report.errors == []
    assert [line for kind, line in report.categorized() if kind == "job-inert"] == [
        _said(staging_case, job, "nothing")]
    _render(staging_case)
    assert _generate(staging_case, monkeypatch) == 0


def test_an_empty_mapping_is_a_mapping(staging_case):
    _declare(staging_case, {"keepalive": {}})
    assert _report(staging_case).errors == []


@pytest.mark.parametrize("value,kind", SOME)
def test_the_switch_report_reads_past_such_a_line(staging_case, value, kind):
    _declare(staging_case, {job: value for job in SWITCH_JOBS})
    fleet, _ = load_fleet(staging_case.paths.fleet_yaml)
    rows = switches.resolve(staging_case.paths, fleet)
    assert rows and "private-sentinel" not in repr(rows)
