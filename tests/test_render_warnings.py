"""An update and a first setup say what the check of the configuration warned about (#2153)."""

import json
from pathlib import Path

import pytest
import yaml

from claudlobby import git_update as updater
from claudlobby.git_update import read_update, status_view
from claudlobby.validator import WARNING_CATEGORIES
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _in_use
from tests.test_first_team_prepared_first import _new

READ = "claudlobby --fleet example config validate"


def _row(category, *bots, team="example", key=None):
    return {"category": category, "meaning": WARNING_CATEGORIES[category], "team": team, "bots": list(bots), "key": key}


def _lines(rows, before=None):
    return updater.warning_lines(rows, before)


def _line(category, who, key="", tail=""):
    return f"  [{category}] {who}: {key}{WARNING_CATEGORIES[category]}{tail}"


# The words

FIRST = [*[_row("repo-overlap")] * 3, _row("env-empty", "lead", "engineer", "reviewer", key="GITHUB_PAT"),
         _row("env-unset", "lead", key="TELEGRAM_BOT_TOKEN_LEAD")]


def test_a_first_setup_lists_each_cause_once_with_the_credentials_first():
    assert _lines(FIRST) == [
        "update: the check of the configuration has 5 warnings. None of them stops this update.",
        _line("env-unset", "example/lead", "TELEGRAM_BOT_TOKEN_LEAD: "),
        _line("env-empty", "example", "GITHUB_PAT: ", " (lead, engineer, reviewer)"),
        _line("repo-overlap", "example", tail=" (3 times)"),
        f"To read them in full: {READ}"]


def test_a_later_update_lists_only_what_is_new():
    assert _lines([*FIRST, _row("skill-missing", "ada")], FIRST) == [
        "update: the check of the configuration has 6 warnings, 1 of them new since the last update. "
        "None of them stops this update.",
        _line("skill-missing", "example/ada"),
        f"To read them all in full: {READ}"]


@pytest.mark.parametrize("before", [FIRST, FIRST[::-1], [*FIRST, _row("skill-missing", "ada")]],
                         ids=["the same", "in another order", "one less"])
def test_an_update_with_nothing_new_is_one_line(before):
    assert _lines(FIRST, before) == [
        "update: the check of the configuration has 5 warnings, none of them new since the last update. "
        f"To read them: {READ}"]


@pytest.mark.parametrize("before", [None, [], FIRST])
def test_a_configuration_without_a_warning_says_nothing(before):
    assert _lines([], before) == []


@pytest.mark.parametrize("before, said", [
    (None, ["has 1 warning. It does not stop this update.", f"To read it in full: {READ}"]),
    ([], ["has 1 warning, and it is new since the last update. It does not stop this update.",
          f"To read it in full: {READ}"]),
    (FIRST[-1:], [f"has 1 warning, and it is not new since the last update. To read it: {READ}"])])
def test_one_warning_is_said_as_one(before, said):
    lines = _lines(FIRST[-1:], before)
    assert [lines[0], *lines[2:]] == ["update: the check of the configuration " + said[0], *said[1:]]


def test_no_more_than_ten_causes_get_a_line_and_the_rest_a_count():
    rows = [_row("env-unset", "lead", key=f"EXAMPLE_KEY_{number}") for number in range(24)]
    lines = _lines(rows)
    assert len(lines) == 13 and lines[11] == "  and 14 more" and "EXAMPLE_KEY_9:" in lines[10]
    assert len(_lines(rows[:10])) == 12 and "more" not in _lines(rows[:10])[10]


SEVEN = ("ada", "bo", "cy", "di", "eve", "fay", "gus")


@pytest.mark.parametrize("rows, said", [
    ([_row("retired-key", *SEVEN)], _line("retired-key", "example", tail=" (ada, bo, cy, di and 3 more)")),
    ([_row("retired-key", bot) for bot in SEVEN],
     _line("retired-key", "example", tail=" (ada, bo, cy, di and 3 more)")),
    ([_row("retired-key", *SEVEN[:4])], _line("retired-key", "example", tail=" (ada, bo, cy, di)")),
    ([_row("retired-key", "ada")] * 2, _line("retired-key", "example/ada", tail=" (2 times)")),
    ([_row("retired-key", "ada", "bo"), _row("retired-key", "ada")],
     _line("retired-key", "example", tail=" (ada, bo; 3 times)")),
])
def test_one_cause_is_one_line_however_many_bots_it_reaches(rows, said):
    assert _lines(rows)[1:-1] == [said]


def test_a_teams_own_warning_and_a_bots_are_two_lines():
    assert _lines([_row("topology", "ada"), _row("topology")])[1:-1] == [
        _line("topology", "example/ada"), _line("topology", "example")]


def test_a_known_cause_that_reaches_another_bot_names_that_one():
    before = [_row("env-empty", "lead", "engineer", key="GITHUB_PAT")]
    lines = _lines([_row("env-empty", "lead", "engineer", "ada", key="GITHUB_PAT")], before)
    assert lines[1:-1] == [_line("env-empty", "example/ada", "GITHUB_PAT: ")]


def test_with_several_teams_the_last_line_names_each_that_has_a_warning():
    rows = [_row("skill-missing", "ada", team="shop"), _row("skill-missing", "ada")]
    each = "claudlobby --fleet TEAM config validate, with TEAM as example or shop"
    assert _lines(rows)[1:] == [_line("skill-missing", "shop/ada"), _line("skill-missing", "example/ada"),
                                f"To read them in full: {each}"]
    assert _lines(rows, rows)[0].endswith(f"To read them: {each}")


DAMAGED = [None, 7, "text", {}, ["text"], [{}], [_row("retired-key") | {"category": None}],
           [_row("retired-key") | {"meaning": 7}], [_row("retired-key") | {"team": ["example"]}],
           [_row("retired-key") | {"bots": "ada"}], [_row("retired-key") | {"bots": [None]}],
           [_row("retired-key") | {"key": 7}], [_row("retired-key") | {"team": "exa\x1b[2Jmple"}],
           [_row("retired-key") | {"meaning": "two\nlines"}],
           *([{name: said for name, said in _row("retired-key").items() if name != left_out}]
             for left_out in _row("retired-key"))]


@pytest.mark.parametrize("damaged", DAMAGED)
def test_a_list_that_cannot_be_read_says_nothing_and_one_before_it_compares_nothing(damaged):
    assert _lines(damaged, FIRST) == [] and _lines(FIRST, damaged) == _lines(FIRST)


# In an update

@pytest.fixture
def case(tmp_path, monkeypatch):
    """A computer whose one team runs, and an update that publishes what its file says now."""
    case = _in_use(tmp_path, monkeypatch)
    case.newest = updater._head(case.installation)
    case.team = case.root / "local/web-app/fleet.yaml"
    return case


def _token_env(case, name):
    body = yaml.safe_load(case.team.read_text())
    body["fleet"]["bots"]["engineer"]["telegram"] = {"token_env": name}
    case.team.write_text(yaml.safe_dump(body, sort_keys=False))


def _update(case, capsys):
    """The answer of a whole update, and what it said of the warnings."""
    capsys.readouterr()
    # Exercise the authored render directly. An operator software update excludes these edits.
    answer = updater.apply_or_continue(case.installation, target=case.newest)
    said = capsys.readouterr().err.splitlines()
    assert case.run_job()["phase"] == "done"
    capsys.readouterr()
    start = next((at for at, line in enumerate(said) if "the check of the configuration" in line), len(said))
    return answer, [line for line in said[start:] if "configuration" in line or line.startswith(("  ", "To read"))]


READ_WEB = "claudlobby --fleet web-app config validate"


def test_an_update_says_what_is_new_and_counts_the_rest(case, capsys):
    [known] = read_update(case.installation)["render_warnings"]
    _token_env(case, "TELEGRAM_TOKEN_ENGINEER")
    answer, said = _update(case, capsys)
    assert said == [
        "update: the check of the configuration has 3 warnings, 2 of them new since the last update. "
        "None of them stops this update.",
        "  [env-unset] web-app/engineer: TELEGRAM_TOKEN_ENGINEER: " + WARNING_CATEGORIES["env-unset"],
        "  [alert-pane-only] web-app: " + WARNING_CATEGORIES["alert-pane-only"],
        f"To read them all in full: {READ_WEB}"]
    assert sorted(answer["update"]["render_warnings"], key=lambda row: row["category"]) == [
        _row("alert-pane-only", team="web-app"),
        _row("env-unset", "engineer", team="web-app", key="TELEGRAM_TOKEN_ENGINEER"), known]
    record = read_update(case.installation)
    assert record["render_warnings"] == answer["update"]["render_warnings"]
    shown = status_view(record)
    assert shown["warnings"] == {"message": "The check of the configuration had 3 warnings when this update was "
                                            f"prepared. To read them: {READ_WEB}"}
    assert "render_warnings" in shown["omitted"] and "render_warnings" not in shown["update"]
    # The next one has nothing new to say.
    assert _update(case, capsys)[1] == [
        "update: the check of the configuration has 3 warnings, none of them new since the last update. "
        f"To read them: {READ_WEB}"]


PASTED = "made_up_token_0123456789"


@pytest.mark.every_push(reason="it guards that no token is shown")
def test_a_token_pasted_in_place_of_its_name_is_in_no_line_and_no_list(case, capsys, monkeypatch):
    _token_env(case, PASTED)
    answer, said = _update(case, capsys)
    assert "  [env-unset] web-app/engineer: " + WARNING_CATEGORIES["env-unset"] in said
    record = read_update(case.installation)
    assert _row("env-unset", "engineer", team="web-app") in record["render_warnings"]
    full = json.loads(_full_status(case, capsys, monkeypatch))
    lists = [update["render_warnings"] for update in (record, answer["update"], full["update"])]
    assert PASTED not in json.dumps([said, lists, status_view(record)["warnings"]])
    assert lists[1:] == lists[:1] * 2


def _full_status(case, capsys, monkeypatch):
    real = updater.runpy.run_path

    def run_path(path, run_name):
        if run_name != "_stable_installation":
            return real(path, run_name=run_name)
        return {"read_installation": lambda _directory: case.installation, "_update_route": lambda _argv: None}
    monkeypatch.setattr(updater.runpy, "run_path", run_path)
    capsys.readouterr()
    assert updater.main(["--root", str(case.root), "host", "update", "status", "--full"]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("kept", ["missing", "damaged", "never said"])
def test_a_list_of_warnings_never_changes_how_an_update_ends(case, capsys, kept):
    """The record before has no list, one that cannot be read, or one that nobody was told: all are listed.
    The last is the update that brought the lines in: its new version keeps the list, and the one before ran it."""
    path = case.root / "state/update.json"
    record = json.loads(path.read_text())
    rows = record.pop("render_warnings")
    _token_env(case, "TELEGRAM_TOKEN_ENGINEER")
    if kept == "never said":
        record.pop("warnings_said", None)
    path.write_text(json.dumps({**record, **{"missing": {}, "damaged": {"render_warnings": [7]},
                                             "never said": {"render_warnings": rows}}[kept]}))
    answer, said = _update(case, capsys)
    assert len(answer["update"]["render_warnings"]) == 3
    assert said[0] == "update: the check of the configuration has 3 warnings. None of them stops this update."
    assert said[-1] == f"To read them in full: {READ_WEB}"


def test_a_first_setup_names_the_missing_token_before_anything_starts(tmp_path, monkeypatch, capsys):
    case, prepare = _new(tmp_path, monkeypatch)
    [team] = (case.root / "local").glob("*/fleet.yaml")
    case.team = Path(team)
    _token_env(case, "TELEGRAM_TOKEN_ENGINEER")
    prepare()
    said = capsys.readouterr().err.splitlines()
    assert "  [env-unset] web-app/engineer: TELEGRAM_TOKEN_ENGINEER: " + WARNING_CATEGORIES["env-unset"] in said
    assert any("warnings. None of them stops this update." in line for line in said) and case.dispatches == []
