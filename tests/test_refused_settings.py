"""A refused setting is named by its place and its kind, and a mistake in a YAML file by what is wrong and where."""

from __future__ import annotations

import pytest

from claudlobby import freshbox, shown_text, validator
from claudlobby.config import load_host_unit_prefix
from claudlobby.loader import frontmatter_error
from claudlobby.path_audit import audit_bot_sources, parse_external_decls, source_findings_error
from tests.test_composer import _make_paths
from tests.test_source_audit import _bot, _fleet

WORD = "not-to-be-repeated"

NO_PATH = {
    "a sign": ("env", f"${{FLEET_ROOT}}/$({WORD})", "'$' at character 15"),
    "a blank": ("env", f"${{FLEET_ROOT}}/a {WORD}", "' ' at character 16"),
    "an empty part": ("env", f"${{FLEET_ROOT}}/a//{WORD}", "two '/' in a row"),
    "more of a name": ("env", f"${{FLEET_ROOT}}{WORD}", "no '/' behind the anchor"),
    "an open anchor": ("env", f"${{FLEET_ROOT:-{WORD}}}", "no '}' behind the anchor's name"),
    "a link": ("secret_files", f"https://user:{WORD}@host/x", "a link"),
    "an anchor of its own": ("secret_files", f"${{FLEET_ROOT}}/{WORD}", "'$' at character 1"),
    "a backtick": ("secret_files", f"a/`{WORD}`", "'`' at character 3"),
    "a folder": ("secret_files", f"{WORD}/", "a '/' at the end"),
    "nothing": ("secret_files", "", "an empty text"),
}


@pytest.mark.parametrize("setting, value, said", NO_PATH.values(), ids=NO_PATH)
def test_a_value_that_is_no_plain_path_is_named_by_what_is_wrong(setting, value, said):
    [found] = audit_bot_sources(_bot(**{setting: {"K": value}}), _fleet())
    text = str(source_findings_error("worker", [found]))
    assert f"  fleet.yaml bots.worker.{setting}.K\n      {found.reason}: {said}\n" in text
    assert found.path == value and WORD not in text


@pytest.mark.parametrize("path, said", [
    *((same, same) for same in ("/opt/x/run.py", "~/creds.json", "/opt/x/**", "/opt/../x", "/")),
    (f"/opt/x/run --with={WORD}", "/opt/x/run…"), (f"/opt/x={WORD}", "/opt/x…"), (f"/opt/x?{WORD}/y", "/opt/x…"),
    (f"/opt/@{WORD}/x", "/opt/…"), (f"//user:{WORD}@host/x", "//user…"), (f"~user/{WORD}", "…"),
    ("/opt/ghp_" + "x" * 20 + "/y", "/opt/…"), ("/opt/" + "x" * 41 + "/y", "/opt/" + "x" * 40 + "…"),
])
def test_a_path_is_shown_as_far_as_it_is_plain(path, said):
    assert shown_text.shown_path(path) == said


def test_a_refused_declaration_shows_the_start_of_its_path():
    with pytest.raises(ValueError) as refused:
        parse_external_decls([{"path": f"/opt/x/run --with={WORD}"}])
    assert str(refused.value).startswith("external_paths['/opt/x/run…'] needs a non-empty 'purpose'")
    assert WORD not in str(refused.value)


def test_the_audit_of_a_new_computer_shows_the_start_of_the_path(tmp_path):
    bot = _bot(env={"K": f"/opt/x/run --with={WORD}"})
    [found] = freshbox._value_findings(bot, _fleet(), _make_paths(tmp_path))
    assert found.detail == "bots.worker.env.K: /opt/x/run… — denied absolute path"


def test_the_script_of_a_job_is_named_by_its_place():
    fleet, report = _fleet(), validator.ValidationReport()
    fleet.defaults = {"jobs": {"nightly": {"script": f"/opt/x/run --with={WORD}"}}}
    validator._validate_timers(fleet, report)
    assert report.errors[0] == ("jobs.nightly.script — timer script path: /opt/x/run… "
                                "(anchor the script on $CLAUDLOBBY_ROOT)")


@pytest.mark.parametrize("head, said", [
    (f"title: a\nnote: {WORD}: x\n", "mapping values are not allowed here, line 3, column 25"),
    (f"title: *{WORD}\n", "an alias that nothing defines, line 2, column 8"),
    ("title: \x07\n", "special characters are not allowed, position 12"),
])
def test_a_mistake_in_a_library_file_is_counted_from_the_start_of_the_file(head, said):
    text = f"---\n{head}---\n\nBody."
    assert frontmatter_error(text) == f"malformed YAML frontmatter: {said}"
    assert frontmatter_error(f"\n{text}") is None  # a head stands on the first line, or it is none


def test_a_mistake_in_the_override_of_this_host_is_named_by_its_place(tmp_path, monkeypatch):
    file = tmp_path / "system.yaml"
    file.write_text(f"host: *{WORD}\n")
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(file))
    with pytest.raises(RuntimeError) as refused:
        load_host_unit_prefix()
    assert str(refused.value) == (f"{file} (this host's override of system.yaml host) does not parse: "
                                  "an alias that nothing defines, line 1, column 7")
