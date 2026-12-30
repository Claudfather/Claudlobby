"""A refused setting is named by its place and its kind, and a mistake in a YAML file by what is wrong and where."""

from __future__ import annotations

import json

import pytest
import yaml

from claudlobby import freshbox, shown_text, validator
from claudlobby.__main__ import main
from claudlobby.composer import compose_bot_conf
from claudlobby.config import _apply_host_override, load_fleet, load_host_unit_prefix
from claudlobby.loader import frontmatter_error, parse_frontmatter
from claudlobby.path_audit import assert_bot_paths, audit_bot_sources, parse_external_decls, source_findings_error
from tests.test_composer import _make_paths
from tests.test_path_audit import _paths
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
    "a way up": ("secret_files", f"{WORD}/../x", "a '..' part"),
    "a line break at the end": ("secret_files", f"{WORD}\n", "'\\n' at character 19"),
    "the same behind an anchor": ("env", f"${{FLEET_ROOT}}/{WORD}\n", "'\\n' at character 33"),
}


@pytest.mark.parametrize("setting, value, said", NO_PATH.values(), ids=NO_PATH)
def test_a_value_that_is_no_plain_path_is_named_by_what_is_wrong(setting, value, said):
    [found] = audit_bot_sources(_bot(**{setting: {"K": value}}), _fleet())
    text = str(source_findings_error("worker", [found]))
    assert f"  fleet.yaml bots.worker.{setting}.K\n      a value for bot.conf that is no plain path: {said}\n" in text
    assert "\n  - write it plain: " in text
    assert found.path == value and WORD not in text


@pytest.mark.parametrize("path, said", [
    *((same, same) for same in ("/opt/x/run.py", "~/creds.json", "/opt/x/**", "/opt/../x", "/")),
    (f"/opt/x/run --with={WORD}", "/opt/x/run…"), (f"/opt/x={WORD}", "/opt/x…"), (f"/opt/x?{WORD}/y", "/opt/x…"),
    (f"/opt/@{WORD}/x", "/opt/…"), (f"//user:{WORD}@host/x", "//user…"), (f"~user/{WORD}", "…"),
    ("/opt/ghp_" + "x" * 20 + "/y", "/opt/…"), ("/opt/" + "x" * 41 + "/y", "/opt/" + "x" * 40 + "…"),
])
def test_a_path_is_shown_as_far_as_it_is_plain(path, said):
    assert shown_text.shown_path(path) == said


PART = "sk-" + "x" * 8


@pytest.mark.parametrize("setting, value", [("secret_files", f"files/{PART}/x"), ("env", f"${{FLEET_ROOT}}/{PART}/x")])
def test_a_path_of_plain_parts_is_taken(tmp_path, setting, value):
    bot = _bot(**{setting: {"K": value}})
    assert audit_bot_sources(bot, _fleet()) == []
    assert f'/{PART}/x"\n' in compose_bot_conf(bot, _fleet(), _make_paths(tmp_path))


@pytest.mark.parametrize("setting, value", [
    ("secret_files", f"files/{PART}/../x"), ("secret_files", f"files/{PART}/x y"),
    ("env", f"${{FLEET_ROOT}}/{PART}/x y"), ("env", f"/opt/{PART}/x")])
def test_a_refused_path_is_named_by_its_place(tmp_path, setting, value):
    bot = _bot(**{setting: {"K": value}})
    text = str(source_findings_error("worker", audit_bot_sources(bot, _fleet())))
    if setting == "secret_files":
        with pytest.raises(ValueError) as refused:
            compose_bot_conf(bot, _fleet(), _make_paths(tmp_path))
        text += str(refused.value)
    assert f"  fleet.yaml bots.worker.{setting}.K\n" in text and PART not in text


def test_a_refused_declaration_shows_the_start_of_its_path():
    with pytest.raises(ValueError) as refused:
        parse_external_decls([{"path": f"/opt/x/run --with={WORD}"}])
    assert str(refused.value).startswith("external_paths entry 1 ('/opt/x/run…') needs a non-empty 'purpose'")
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
    ("title: a\nas_of: 2026-13-45\n", "a date or a time that does not exist, line 3, column 8"),
    ("as_of: 2026-01-01T00:00:00+99:99\n", "a date or a time that does not exist, line 2, column 8"),
    *((f"title: !!{tag} {WORD}\n", "a value that does not fit its type, line 2, column 8")
      for tag in ("int", "float", "bool", "timestamp")),
])
def test_a_mistake_in_a_library_file_is_counted_from_the_start_of_the_file(head, said):
    text = f"---\n{head}---\n\nBody."
    assert frontmatter_error(text) == f"malformed YAML frontmatter: {said}"
    assert frontmatter_error(f"\n{text}") is None  # a head stands on the first line, or it is none


def test_a_head_with_a_date_that_does_not_exist_is_dropped_like_any_other_mistake():
    assert parse_frontmatter("---\nas_of: 2026-13-45\n---\n\nBody.") == ({}, "Body.")


@pytest.mark.parametrize("fields, said", [
    (f"enroll: {WORD}", ".enroll must be true or false, got a text"),
    (f"MADE UP {WORD}: 1", ": no host job has such a field: MADE…"),
    ("{5: 1, enrol: false}", ": no host job has such a field: 5, enrol"),
])
def test_a_wrong_field_of_a_job_of_this_host_is_named_by_its_place(tmp_path, fields, said):
    file = tmp_path / "system.yaml"
    file.write_text(f"host:\n  jobs:\n    nightly:\n      {fields}\n")
    with pytest.raises(RuntimeError) as refused:
        _apply_host_override({"nightly": {"enroll": True}}, file)
    assert str(refused.value).endswith(f"host.jobs.nightly{said}")


def test_a_path_in_composed_wiring_is_shown_as_far_as_it_is_plain(tmp_path):
    paths = _paths(tmp_path)
    folder = paths.bot_runtime("worker")
    folder.mkdir(parents=True, exist_ok=True)
    flat = f"{paths.root}/local/test-fleet/dist/run"
    (folder / ".mcp.json").write_text(f'{{"x": "{flat}={WORD}"}}')
    with pytest.raises(ValueError) as refused:
        assert_bot_paths(_bot(), _fleet(), paths)
    assert f"  .mcp.json: {flat}…\n" in str(refused.value) and WORD not in str(refused.value)


@pytest.mark.parametrize("setting", ["env", "secret_files"])
def test_a_finding_shows_the_start_of_its_variable(setting):
    found = audit_bot_sources(_bot(**{setting: {f"MADE-UP {WORD}": "/opt/x"}}), _fleet())
    assert {one.source for one in found} == {f"bots.worker.{setting}.MADE-UP…"}
    assert [(one.reason, one.shown) for one in found] == [
        ("denied absolute path", "/opt/x"), ("a name that no shell variable can have", "'-' at character 5")]


def test_a_reserved_variable_shows_its_start():
    fleet, report = _fleet(), validator.ValidationReport()
    fleet.bots = {"worker": _bot(env={f"GH_MENTION_ {WORD}": "1"})}
    validator._validate_reserved_env(fleet, report)
    [said] = report.errors
    assert said.startswith("bot 'worker': env key 'GH_MENTION_…' can't be set") and WORD not in said


NO_NAME = "a name that no shell variable can have"
NO_PLAIN = "a value for bot.conf that is no plain path"


@pytest.mark.parametrize("setting, said", [
    ("env: {MADE-UP: x}", f"env.MADE-UP — {NO_NAME}: '-' at character 5"),
    ("env: {9LIVES: x}", f"env.9LIVES — {NO_NAME}: a digit at the start"),
    ("env: {5: x}", f"env.5 — {NO_NAME}: a number"),
    ("env: {K: 5}", "env.K — a text is needed: a number"),
    ("secret_files: {MADE-UP: files/x}", f"secret_files.MADE-UP — {NO_NAME}: '-' at character 5"),
    ("secret_files: {K: 5}", "secret_files.K — a text is needed: a number"),
    ("secret_files: {K: }", "secret_files.K — a text is needed: nothing"),
    ("secret_files: {K: files/../x}", f"secret_files.K — {NO_PLAIN}: a '..' part"),
    ("{secret_files: {K: /srv/x}, external_paths: [{path: /srv/x, purpose: a}]}",
     f"secret_files.K — {NO_PLAIN}: a '/' at the start"),
    ("secret_files: {K: /srv/x}", "secret_files.K — denied absolute path: /srv/x"),
    ("env: {K: '${FLEET_ROOT}/a b'}", f"env.K — {NO_PLAIN}: ' ' at character 16"),
])
def test_validate_names_what_generate_refuses(fleet_dir, capsys, setting, said):
    file = fleet_dir / "fleet.yaml"
    document = yaml.safe_load(file.read_text())
    document["fleet"]["bots"]["lead"].update(yaml.safe_load(setting))
    file.write_text(yaml.safe_dump(document))
    assert main(["--root", str(fleet_dir), "--json", "config", "validate"]) == 4
    [error] = [one for one in json.loads(capsys.readouterr().out)["data"]["errors"] if "bots.lead." in one]
    advice, tips = "", []
    if "path" in said:
        advice = " (anchor on FLEET_ROOT/BOT_DIR/CLAUDLOBBY_ROOT, declare in external_paths, or write a plain path)"
        tips = ["anchor it", "declare it", "behind the anchor in env.", "Triage"]
    if "path" in said and said.startswith("secret_files"):  # it takes only a path from the team's folder
        advice, tips = " (write a plain path from the team's folder)", ["from the team's folder in secret_files."]
    assert error == f"bot 'lead': bots.lead.{said}{advice}"
    fleet = load_fleet(file)[0]
    text = str(source_findings_error("lead", audit_bot_sources(fleet.bots["lead"], fleet)))
    assert said.partition(" — ")[2] in text
    assert [one for one in ("anchor it", "declare it", "behind the anchor in env.",
                            "from the team's folder in secret_files.", "Triage") if one in text] == tips


def test_a_mistake_in_the_override_of_this_host_is_named_by_its_place(tmp_path, monkeypatch):
    file = tmp_path / "system.yaml"
    file.write_text(f"host: *{WORD}\n")
    monkeypatch.setenv("CLAUDLOBBY_HOST_SYSTEM_YAML", str(file))
    with pytest.raises(RuntimeError) as refused:
        load_host_unit_prefix()
    assert str(refused.value) == (f"{file} (this host's override of system.yaml host) does not parse: "
                                  "an alias that nothing defines, line 1, column 7")
