"""`account_connectors: false` keeps a bot away from the connections of the Claude account it runs on."""
from pathlib import Path

import pytest
import yaml

from claudlobby.composer import compose_settings_local
from claudlobby.commands.setup import _template_content
from claudlobby.config import load_fleet_snapshot, scalar_config_origin
from claudlobby.validator import validate
from tests.conftest import load_test_fleet, make_paths
from tests.package_fixtures import git_package

KEY = "disableClaudeAiConnectors"


def _fleet(fleet_dir: Path, *, default=None, **bots):
    """The fixture fleet with the setting under defaults and per bot (``worker-1`` is ``worker_1``)."""
    path = fleet_dir / "fleet.yaml"
    document = yaml.safe_load(path.read_text())
    body = document["fleet"]
    if default is not None:
        body.setdefault("defaults", {})["account_connectors"] = default
    for bot, keys in bots.items():
        body["bots"][bot.replace("_", "-")].update(keys)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return load_test_fleet(fleet_dir), make_paths(fleet_dir)


def _settings(fleet, paths, bot):
    return compose_settings_local(fleet.bots[bot], fleet, paths)


def test_a_team_without_the_line_is_unchanged(fleet_dir):
    fleet, paths = _fleet(fleet_dir)
    assert all(KEY not in _settings(fleet, paths, bot) for bot in fleet.bots)


def test_the_default_reaches_every_bot_and_one_bot_can_differ(fleet_dir):
    fleet, paths = _fleet(fleet_dir, default=False, lead={"account_connectors": True})
    assert _settings(fleet, paths, "worker-1")[KEY] is True
    # Never a false: it could not turn the connections back on.
    assert KEY not in _settings(fleet, paths, "lead")


def test_one_bot_can_be_the_only_one(fleet_dir):
    fleet, paths = _fleet(fleet_dir, lead={"account_connectors": False})
    assert _settings(fleet, paths, "lead")[KEY] is True
    assert KEY not in _settings(fleet, paths, "worker-1")


def test_an_empty_value_is_unset(fleet_dir):
    fleet, paths = _fleet(fleet_dir, default=False, lead={"account_connectors": None})
    assert _settings(fleet, paths, "lead")[KEY] is True


@pytest.mark.parametrize("bot, default, source", [
    ({"account_connectors": True}, False, ("bot", "fleet.bots.lead.account_connectors")),
    ({"account_connectors": None}, False, ("fleet.defaults", "fleet.defaults.account_connectors")),
    ({}, None, ("built_in", None)),
])
def test_config_explain_names_where_it_was_set(fleet_dir, bot, default, source):
    fleet, _ = _fleet(fleet_dir, default=default, lead=bot)
    assert scalar_config_origin(fleet_dir / "fleet.yaml", fleet.defaults, "account_connectors", bot="lead") == source


def test_a_word_that_is_not_true_or_false_is_refused(fleet_dir):
    with pytest.raises(ValueError, match="account_connectors"):
        _fleet(fleet_dir, default="off please")


@pytest.mark.parametrize("integration", ["gmail", "google-calendar"])
def test_an_integration_that_needs_them_is_refused_while_they_are_off(fleet_dir, integration):
    def refusals(fleet, paths):
        return [error for error in validate(fleet, paths).errors if "account_connectors" in error]

    fleet, paths = _fleet(fleet_dir, default=False, lead={"integrations": [integration]})
    (refusal,) = refusals(fleet, paths)
    assert "bot 'lead'" in refusal and integration in refusal
    assert not refusals(*_fleet(fleet_dir, lead={"account_connectors": True}))


def test_a_team_without_the_line_may_still_use_them(fleet_dir):
    fleet, paths = _fleet(fleet_dir, lead={"integrations": ["gmail"]})
    assert not [error for error in validate(fleet, paths).errors if "account_connectors" in error]


def test_a_team_started_from_a_ready_made_file_has_them_off(tmp_path):
    content = _template_content("project-team", "my-team", None, "Bake bread.", project_new="my-project",
                                package=git_package(tmp_path / "data"))
    fleet, _ = load_fleet_snapshot(tmp_path / "fleet.yaml", content, None)
    assert {bot.account_connectors for bot in fleet.bots.values()} == {False}


def test_every_shipped_team_file_has_the_line():
    teams = Path(__file__).resolve().parents[1] / "examples/teams"
    files = sorted(teams.glob("*/fleet.yaml"))
    assert files
    for path in files:
        assert yaml.safe_load(path.read_text())["fleet"]["defaults"]["account_connectors"] is False, path
