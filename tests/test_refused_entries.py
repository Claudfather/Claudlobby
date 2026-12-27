"""A refused entry of fleet.yaml is named by its place and its keys: what it holds is not repeated."""

from __future__ import annotations

import pytest
import yaml

from claudlobby import newbot, shown_text
from claudlobby.commands._helpers import _load_fleet_or_exit
from claudlobby.config import _coerce_bot
from claudlobby.path_audit import assert_bot_sources
from claudlobby.paths import Paths
from tests.package_fixtures import source_package
from tests.test_infra_spec import fleet_root, pi, read
from tests.test_newbot import _wizard_answers
from tests.test_source_audit import _fleet

TEXT = "not to be repeated"
WORD = "not-to-be-repeated"  # where YAML takes one word only
GOOD_PATH = {"path": "/opt/tool", "purpose": "a tool"}

REFUSED = {
    "tools, two names in one entry": (
        {"tools": ["notes", {"notes": {}, "other": TEXT}]},
        "tools entry 2 has no usable form, got a mapping with the keys notes, other"),
    "tools, a list in the list": ({"tools": [[TEXT]]}, "tools entry 1 has no usable form, got a list of 1"),
    "external_paths, a text": (
        {"external_paths": [GOOD_PATH, TEXT]},
        "external_paths entry 2 must be a mapping with 'path' and 'purpose', got a text"),
    "external_paths, no path": (
        {"external_paths": [{"purpose": TEXT, "note": TEXT}]},
        "external_paths entry 1 needs a non-empty 'path', got a mapping with the keys note, purpose"),
    "external_paths, no purpose": ({"external_paths": [{"path": TEXT}]}, "external_paths entry 1 needs a non-empty 'purpose'"),
    "external_paths, not absolute": (
        {"external_paths": [{"path": TEXT, "purpose": "a tool"}]}, "external_paths entry 1 must be an absolute path"),
    "system_defaults, a text": (
        {"system_defaults": TEXT}, "system_defaults must be a mapping such as {skills: false}, got a text"),
    "git_credentials, no name": (
        {"git_credentials": {"my-org": TEXT}},
        "git_credentials['my-org'] must be an env var NAME (e.g. MYORG_GITHUB_PAT), not the token itself"),
    "git_credentials, a key that is no org": (
        {"git_credentials": {"my-org": "MY_PAT", TEXT: "MY_PAT"}}, "git_credentials key 2 (not…) is not a valid GitHub org name"),
    "git_credentials, a key with a repo": (
        {"git_credentials": {f"{TEXT}/repo": "MY_PAT"}}, "git_credentials key 1 (not…) must be an org name, not 'org/repo'"),
    "credential_sources, a key that is no name": (
        {"credential_sources": {"MY_PAT": "literal", TEXT: "literal"}},
        "credential_sources key 2 (not…) must be an env var NAME"),
    "github_app.slug": ({"github_app": {"slug": TEXT}}, "github_app.slug must be the App URL slug"),
    "github_app.bot_user_id": (
        {"github_app": {"bot_user_id": TEXT}},
        "github_app.bot_user_id must be a positive integer (the App BOT USER id, not the App id), got a text"),
    "github_app.orgs, a text": ({"github_app": {"orgs": TEXT}}, "github_app.orgs must be a list of org names, got a text"),
    "github_app.orgs, a mapping in the list": (
        {"github_app": {"orgs": ["my-org", {"a": TEXT}]}},
        "github_app.orgs entry 2 must be an org name, got a mapping with the key a"),
    "github_app.orgs, no org name": (
        {"github_app": {"orgs": ["my-org", TEXT]}}, "github_app.orgs entry 2 is not a valid GitHub org name"),
    "github_app.orgs, a repo": (
        {"github_app": {"orgs": ["my-org", f"{TEXT}/repo"]}}, "github_app.orgs entry 2 must be an org name, not 'org/repo'"),
}


def _refusal(bot: dict, defaults: dict | None = None) -> str:
    with pytest.raises(ValueError) as refused:
        _coerce_bot("worker", {"expertise": ["eng"], **bot}, defaults or {})
    return str(refused.value)


@pytest.mark.parametrize("entry, said", REFUSED.values(), ids=REFUSED)
def test_a_refused_entry_is_named_by_its_place_and_its_keys(entry, said):
    refusal = _refusal(entry)
    assert f"bot 'worker': {said}" in refusal
    assert TEXT not in refusal


def test_an_entry_is_counted_in_its_own_list():
    """A bot's list is joined to the team's, and each is numbered as it stands in the file."""
    assert "bot 'worker': external_paths entry 1 " in _refusal({"external_paths": [TEXT]}, {"external_paths": [GOOD_PATH]})
    assert "defaults: external_paths entry 2 " in _refusal({"external_paths": [GOOD_PATH]}, {"external_paths": [GOOD_PATH, TEXT]})


def test_an_absolute_path_is_named_by_itself():
    assert "external_paths['/opt/**'] is too broad" in _refusal({"external_paths": [{"path": "/opt/**", "purpose": "a tool"}]})


def test_a_denied_path_is_named_without_the_rest_of_its_setting():
    bot = _coerce_bot("worker", {"expertise": ["eng"], "env": {"REPORT": f"/Users/x/report.md:{TEXT}"}}, {})
    with pytest.raises(ValueError) as refused:
        assert_bot_sources(bot, _fleet())
    assert "env.REPORT" in str(refused.value) and "/Users/x/report.md" in str(refused.value)
    assert TEXT not in str(refused.value)


NOT_YAML = {
    "a second colon": (f"fleet:\n  env: A: {TEXT}\n", "mapping values are not allowed here, line 2, column 9"),
    "a tab": (f"fleet:\n\tname: {TEXT}\n", "found character '\\t' that cannot start any token, line 2, column 1"),
    "an open bracket": (f"fleet: [{TEXT}\n", "expected ',' or ']', but got '<stream end>', line 2, column 1"),
    "an alias": (f"fleet: *{WORD}\n", "line 1, column 8"),
    "a tag": (f"fleet: !{WORD} x\n", "line 1, column 8"),
}


@pytest.mark.parametrize("text, said", NOT_YAML.values(), ids=NOT_YAML)
def test_a_yaml_error_says_what_and_where_without_the_line(text, said):
    with pytest.raises(yaml.YAMLError) as refused:
        yaml.safe_load(text)
    assert shown_text.shown_error(refused.value) == said


def test_any_other_error_keeps_its_words():
    assert shown_text.shown_error(ValueError("fleet.manager is missing")) == "fleet.manager is missing"


@pytest.fixture
def broken(tmp_path):
    """A data root whose second team's file has a YAML mistake: (root, its file)."""
    root = fleet_root(tmp_path, NOT_YAML["a second colon"][0])
    return root, root / "local" / "second" / "fleet.yaml"


def test_a_command_that_loads_the_team_says_it_so(broken, caplog):
    root, file = broken
    with pytest.raises(SystemExit):
        _load_fleet_or_exit(Paths(root=root, fleet_dir=file.parent, package=source_package()))
    assert f"invalid YAML in {file}: mapping values are not allowed here, line 2, column 9" in caplog.text
    assert TEXT not in caplog.text


def test_the_new_bot_questions_say_it_so(broken, caplog, monkeypatch):
    root, file = broken
    answers = iter(_wizard_answers(""))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    newbot.interactive_collect(Paths(root=root, fleet_dir=file.parent, package=source_package()))
    assert "could not load fleet.yaml for team listing: mapping values are not allowed here, line 2" in caplog.text
    assert TEXT not in caplog.text


def test_the_count_of_bots_says_it_so(broken):
    root, file = broken
    said = read(pi(), root)[0]["bots"]["unreadable"]
    assert said == f"{file.resolve()} cannot be read: mapping values are not allowed here, line 2, column 9"


@pytest.mark.parametrize("value, shape", [
    ({"b": TEXT, "a": TEXT}, "a mapping with the keys a, b"), ({TEXT: 1}, "a mapping with the key not…"), ({}, "an empty mapping"),
    ([TEXT, TEXT], "a list of 2"), ([], "an empty list"), (TEXT, "a text"), ("", "an empty text"),
    (True, "true"), (7, "a number"), (0.5, "a number"), (None, "nothing"), (yaml.safe_load("2026-01-01"), "a date"),
])
def test_a_shape_says_what_a_value_is(value, shape):
    assert shown_text.shown_shape(value) == shape
