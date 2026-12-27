"""The reader for a pasted list of keys (`claudlobby.pasted_keys`)."""

from __future__ import annotations

import pytest
import yaml

from claudlobby import dotenv, pasted_keys
from claudlobby.pasted_keys import (NOT_A_NAME, POINTS, SEVERAL_LINES, TWICE, UNCLEAR, UNDER_A_HEADING, UNREAD, read)

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


def _left(text: str) -> list[tuple]:
    return [(one.lines, one.why) for one in read(text).left]


@pytest.mark.parametrize("line", [
    "SENTRY_AUTH_TOKEN: made-up", "SENTRY_AUTH_TOKEN:   made-up  ", 'SENTRY_AUTH_TOKEN: "made-up"', "SENTRY_AUTH_TOKEN: 'made-up'",
    'SENTRY_AUTH_TOKEN = "made-up"', "SENTRY_AUTH_TOKEN = 'made-up'", '"SENTRY_AUTH_TOKEN" = "made-up"',
    "SENTRY_AUTH_TOKEN=made-up", "export SENTRY_AUTH_TOKEN=made-up", "export SENTRY_AUTH_TOKEN='made-up'",
    "  SENTRY_AUTH_TOKEN=made-up"])
def test_each_notation_gives_the_name_and_the_value(line):
    pasted = read(f"# a comment\n\n{line}\n")
    assert (pasted.values, pasted.line, pasted.left, pasted.cut) == ({"SENTRY_AUTH_TOKEN": "made-up"},
    {"SENTRY_AUTH_TOKEN": 3}, [], set())


#: What the libraries read as text too. YAML's is asked for text alone, since it takes 0123 and yes for something else.
_VALUES = ["made-up", "sk_live.AZ-09~+/=", "0123", "1e5", "yes", "a b", "http://ha.example:8123", "a#b", 'a"b', "x\\y",
    "$2b$10$abc", "2026-12-27"]


@pytest.mark.parametrize("value", _VALUES)
def test_the_values_are_those_that_yaml_reads(value):
    quoted = value.replace("\\", "\\\\").replace('"', '\\"')
    text = f"A_KEY: {value}  # a comment\nB_KEY: '{value}'\nC_KEY: \"{quoted}\"\nD_KEY:\nE_KEY: ''\nF_KEY: ~\n"
    theirs = yaml.load(text, yaml.BaseLoader)
    assert read(text).values == {name: said for name, said in theirs.items() if said not in ("", "~")}
    assert read(text).values == dict.fromkeys(("A_KEY", "B_KEY", "C_KEY"), value) and not read(text).left


@pytest.mark.parametrize("value", _VALUES)
def test_the_values_are_those_that_toml_reads(value):
    quoted = value.replace("\\", "\\\\").replace('"', '\\"')
    text = f"A_KEY = '{value}'  # a comment\nB_KEY=\"{quoted}\"\nC_KEY = ''\n\"D_KEY\" = '{value}'\n"
    assert read(text).values == {name: said for name, said in tomllib.loads(text).items() if said}
    assert len(read(text).values) == 3 and not read(text).left


@pytest.mark.parametrize("value", _VALUES)
def test_the_line_that_is_written_for_a_key_reads_as_that_key(value):
    text = dotenv.key_line("A_KEY", value)
    assert read(text).values == dotenv.parse(text) == {"A_KEY": value}


@pytest.mark.parametrize("line", ["A_KEY:", "A_KEY: ", "A_KEY=", "A_KEY = ", 'A_KEY=""', "A_KEY: ''", "A_KEY: null",
    "A_KEY: ~", "A_KEY: # none yet",
                                  "A_KEY= # none yet", "# A_KEY=old", "", "---"])
def test_a_line_without_a_value_changes_nothing(line):
    assert read(f"{line}\nB_KEY=x") == pasted_keys.Pasted({"B_KEY": "x"}, {"B_KEY": 2})


@pytest.mark.parametrize("line, why", [
    ("made-up-secret", UNREAD), ("A_KEY:made-up", UNREAD), ("- A_KEY=made-up", UNREAD), ("{A_KEY: made-up}", UNREAD),
    ("https://made.up/x", UNREAD),
    ("a_key: made-up", NOT_A_NAME), ("a.key = 'made-up'", NOT_A_NAME), ("PATH=made-up", NOT_A_NAME),
    ("A_KEY: [made-up]", UNCLEAR), ("A_KEY: {made: up}", UNCLEAR), ("A_KEY = ['made-up']", UNCLEAR), ("A_KEY: &made up", UNCLEAR),
    ("A_KEY: *made", UNCLEAR), ("A_KEY: made: up", UNCLEAR), ('A_KEY="made\\nup"', UNCLEAR), ('A_KEY="made" up', UNCLEAR),
    ("A_KEY='made-up", UNCLEAR),
    ("A_KEY=$MADE_UP", POINTS), ('A_KEY="${MADE_UP}"', POINTS), ("A_KEY=$(made up)", POINTS), ("A_KEY=`made up`", POINTS)])
def test_a_line_that_cannot_be_told_is_left_out_by_its_number_alone(line, why):
    pasted = read(f"B_KEY=x\n{line}\nC_KEY=y")
    assert pasted.values == {"B_KEY": "x", "C_KEY": "y"}
    assert [(one.lines, one.why) for one in pasted.left] == [((2,), why)]
    assert "made" not in repr(pasted).lower() and "a_key" not in repr(pasted).lower()


@pytest.mark.parametrize("text, lines", [
    ("A_KEY: |\n  made\n  up", (2, 4)), ("A_KEY: >-\n  made\n\n  up", (2, 5)), ("A_KEY: made\n  up", (2, 3)),
    ("A_KEY=made\n  up", (2, 3)),
    ('A_KEY="made\nup"', (2, 3)), ('A_KEY="""\nmade\nup\n"""', (2, 5)),
    ("A_KEY='-----BEGIN KEY-----\nmade\nup\n-----END KEY-----'", (2, 5))])
def test_a_value_of_several_lines_is_left_out_whole(text, lines):
    pasted = read(f"B_KEY=x\n{text}\nC_KEY=y")
    assert pasted.values == {"B_KEY": "x", "C_KEY": "y"} and _left(f"B_KEY=x\n{text}\nC_KEY=y") == [(lines, SEVERAL_LINES)]


def test_lines_that_are_no_keys_are_told_as_one_stretch():
    assert _left("-----BEGIN KEY-----\nmade\nup\n-----END KEY-----\nA_KEY=x\nmade") == [((1, 4), UNREAD), ((6,), UNREAD)]


@pytest.mark.parametrize("text", ["keys:\n  A_KEY: x\n\n  # more\n  B_KEY: y\n", "[keys]\nA_KEY = 'x'\nB_KEY = 'y'\n",
    "---\nA_KEY: x\nB_KEY: y\n---\n",
                                  "# mine\n---\nkeys:\n    A_KEY: x\n    B_KEY: y\n"])
def test_the_heading_that_names_nobody_changes_nothing(text):
    pasted = read(text)
    assert pasted.values == {"A_KEY": "x", "B_KEY": "y"} and not pasted.left


@pytest.mark.parametrize("text, values, lines", [
    ("A_KEY: x\nvera:\n  B_KEY: y\n  # more\n  C_KEY: z\nD_KEY: w", {"A_KEY": "x", "D_KEY": "w"}, (2, 5)),
    ("vera:\n  B_KEY:\n  C_KEY: z", {}, (1, 3)),
    ("keys:\n  A_KEY: x\n  vera:\n    B_KEY: y\n  D_KEY: w", {"A_KEY": "x", "D_KEY": "w"}, (3, 4)),
    ("SENTRY:\n  - A_KEY=x\nD_KEY: w", {"D_KEY": "w"}, (1, 2)),
    ("A_KEY='x'\n[vera]\nB_KEY='y'\n\n[keys]\nD_KEY='w'", {"A_KEY": "x", "D_KEY": "w"}, (2, 3)),
    ("[[vera]]\nB_KEY='y'", {}, (1, 2)),
    ("[[keys]]\nB_KEY='y'\n[keys]\nA_KEY='x'", {"A_KEY": "x"}, (1, 2)),
    ("[keys]\nA_KEY='x'\n[keys.vera]  # hers\nB_KEY='y'", {"A_KEY": "x"}, (3, 4)),
    ("A_KEY: x\n---\nB_KEY: y\nC_KEY: z\n", {"A_KEY": "x"}, (2, 4))])
def test_what_stands_under_another_heading_goes_to_nobody(text, values, lines):
    """It can be meant for one bot alone, and all of a paste goes to one place."""
    assert read(text).values == values and _left(text) == [(lines, UNDER_A_HEADING)]


def test_a_heading_with_nothing_under_it_is_not_told():
    assert read("[vera]\n\n[keys]\nA_KEY='x'\nvera:\n") == pasted_keys.Pasted({"A_KEY": "x"}, {"A_KEY": 4})


def test_a_value_that_was_cut_at_a_comment_is_told_by_its_name():
    pasted = read("A_KEY: made # up\nB_KEY=made #up\nC_KEY='made # up'  # mine\nD_KEY=made#up\nE_KEY= # none")
    assert pasted.values == {"A_KEY": "made", "B_KEY": "made", "C_KEY": "made # up", "D_KEY": "made#up"}
    assert pasted.cut == {"A_KEY", "B_KEY"}


def test_one_name_with_two_values_is_left_out_and_with_the_same_one_twice_is_not():
    pasted = read("A_KEY=x\nB_KEY: y\nA_KEY: z # other\nB_KEY=y\nA_KEY=\n")
    assert (pasted.values, pasted.line, pasted.cut) == ({"B_KEY": "y"}, {"B_KEY": 2}, set())
    assert [(one.lines, one.why) for one in pasted.left] == [((1, 3), TWICE)]


def test_line_breaks_of_every_system_count_the_same():
    for end in ("\n", "\r\n", "\r"):
        assert read(end.join(["\ufeffA_KEY=x", "made", "B_KEY: y", ""])) == pasted_keys.Pasted(
            {"A_KEY": "x", "B_KEY": "y"}, {"A_KEY": 1, "B_KEY": 3}, set(), [pasted_keys.LeftOut((2,), UNREAD)])


