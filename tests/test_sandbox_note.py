"""#1667 — ``config validate`` says, in a note, when a bot's sandbox lists are not
applied because its sandbox is off. A note is no warning: no exit status, warning
count or other reader of the check changes with it."""

from __future__ import annotations

import json

import pytest
import yaml

from claudlobby.__main__ import main
from claudlobby.config import DEFAULT_PLUGINS, load_fleet
from claudlobby.doctor import DoctorReport, check_fleet_validation
from claudlobby.paths import Paths
from claudlobby.validator import validate
from tests.package_fixtures import source_package

DOMAINS = {"network_allowed_domains": ["api.github.com"]}
WRITES = {"filesystem_allow_write": ["/srv/out"]}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    plugins = tmp_path / "home" / ".claude" / "plugins"  # installed, or the check warns of an empty home
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(json.dumps({"plugins": {name: [{"scope": "user"}] for name in DEFAULT_PLUGINS}}))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GITHUB_PAT", "ghp_test")
    monkeypatch.setenv("TELEGRAM_TOKEN_LEAD", "123:abc")
    monkeypatch.setenv("TELEGRAM_TOKEN_WORKER1", "456:def")


def _team(root, defaults=None, bots=None, extra=0):
    path = root / "fleet.yaml"
    document = yaml.safe_load(path.read_text())
    team = document["fleet"]
    for number in range(2, 2 + extra):
        team["bots"][f"w{number}"] = {"expertise": ["software-engineering"]}
    if defaults is not None:
        team["defaults"]["sandbox"] = defaults
    for name, sandbox in (bots or {}).items():
        team["bots"][name]["sandbox"] = sandbox
    path.write_text(yaml.safe_dump(document, sort_keys=False))


@pytest.fixture
def fleet_dir(fleet_dir):
    """The shared team with a repo for its manager and its check-in on, so the check has nothing to warn
    about."""
    path = fleet_dir / "fleet.yaml"
    document = yaml.safe_load(path.read_text())
    document["fleet"]["bots"]["lead"]["scope"] = {"org": "example-org", "repos": ["example-repo"]}
    document["fleet"]["defaults"]["jobs"] = {"manager-checkin": {"enroll": True}}
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return fleet_dir


def _checked(root):
    fleet, _ = load_fleet(root / "fleet.yaml")
    return fleet, Paths(root=root, fleet_dir=None, package=source_package())


def _notes(root):
    return validate(*_checked(root)).notes


def _run(root, capsys, *options):
    rc = main(["--root", str(root), "--json", "config", "validate", *options])
    return rc, json.loads(capsys.readouterr().out)


def test_one_note_names_four_bots_and_counts_the_rest(fleet_dir):
    _team(fleet_dir, defaults=DOMAINS, extra=4)
    assert _notes(fleet_dir) == [
        "sandbox.enabled is off for lead, worker-1, w2, w3 and 2 more, so their sandbox lists are not "
        "applied. Turn it on once the lists name everything these bots need, or remove the lists."]


def test_a_single_bot_is_named_in_the_singular(fleet_dir):
    _team(fleet_dir, bots={"worker-1": {"enabled": False, **WRITES}})
    assert _notes(fleet_dir) == [
        "sandbox.enabled is off for worker-1, so its sandbox lists are not applied. "
        "Turn it on once the lists name everything this bot needs, or remove the lists."]


@pytest.mark.parametrize("sandbox", [
    None,
    {"enabled": False},
    {"auto_allow_bash": True},
    {"network_allowed_domains": [], "filesystem_allow_write": []},
    {"enabled": True, **DOMAINS, **WRITES},
], ids=["no-block", "off-no-list", "auto-allow-only", "empty-lists", "on"])
def test_no_note_without_a_declared_list_that_is_off(fleet_dir, sandbox):
    _team(fleet_dir, defaults=sandbox)
    assert _notes(fleet_dir) == []


def test_a_bot_that_turns_the_sandbox_on_is_not_named(fleet_dir):
    _team(fleet_dir, defaults={"enabled": False, **DOMAINS}, bots={"lead": {"enabled": True}})
    (note,) = _notes(fleet_dir)
    assert note.startswith("sandbox.enabled is off for worker-1, so its")


def test_strict_passes_with_a_note_and_json_carries_it_beside_the_warnings(fleet_dir, capsys):
    rc, before = _run(fleet_dir, capsys, "--strict")
    assert rc == 0 and before["data"]["notes"] == []
    _team(fleet_dir, defaults=DOMAINS)
    rc, after = _run(fleet_dir, capsys, "--strict")
    assert rc == 0 and after["ok"] is True
    assert len(after["data"]["notes"]) == 1
    for key in ("errors", "warnings", "warning_count", "warning_categories"):
        assert after["data"][key] == before["data"][key]


def test_a_failing_strict_run_fails_as_before_and_still_says_the_note(fleet_dir, monkeypatch, capsys):
    monkeypatch.delenv("TELEGRAM_TOKEN_LEAD")
    rc_before, before = _run(fleet_dir, capsys, "--strict")
    _team(fleet_dir, defaults=DOMAINS)
    rc, after = _run(fleet_dir, capsys, "--strict")
    assert rc == rc_before != 0 and after["error"]["message"] == before["error"]["message"]
    assert after["data"]["notes"] and "note: sandbox.enabled is off" in after["error"]["hint"]


def test_a_note_does_not_grow_a_warning_baseline(fleet_dir, tmp_path, capsys):
    base = tmp_path / "baseline.json"
    assert _run(fleet_dir, capsys, "--warn-baseline", str(base), "--write")[0] == 0
    _team(fleet_dir, defaults=DOMAINS)
    rc, result = _run(fleet_dir, capsys, "--warn-baseline", str(base))
    assert rc == 0 and result["ok"] is True and result["data"]["notes"]


def test_the_text_says_note_before_the_ok_line(fleet_dir, capsys):
    _team(fleet_dir, defaults=DOMAINS)
    assert main(["--root", str(fleet_dir), "config", "validate"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2].startswith("note: sandbox.enabled is off for lead and worker-1, so their ")
    assert lines[-1].startswith("fleet.yaml OK (")


def test_host_doctor_does_not_take_a_note_for_a_warning(fleet_dir):
    _team(fleet_dir, defaults=DOMAINS)
    report = DoctorReport()
    check_fleet_validation(*_checked(fleet_dir), report)
    (rung,) = [check for check in report.checks if check.name == "fleet-yaml"]
    assert rung.status == "pass"
