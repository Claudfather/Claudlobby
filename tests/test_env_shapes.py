"""``env:`` or ``secret_files:`` in fleet.yaml written as no mapping is named by its place and its kind.

Written as a list, a text, a number or ``true``, it ended ``config explain``, ``config validate`` and composing
in an internal error. The same was true of a ``secret_files:`` entry that is no text, in ``config explain``.
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import date
from types import SimpleNamespace

import pytest
import yaml

from claudlobby import config_staging
from claudlobby.__main__ import main
from claudlobby.commands.core import cmd_generate
from claudlobby.composer import compose_bot
from claudlobby.config import NoMappingError, load_fleet
from claudlobby.config_plan import PlanError
from claudlobby.path_audit import assert_bot_sources
from tests.test_config_staging import _tree, staging_case  # noqa: F401

WORD = "not-to-be-repeated"
# What can be written in the place of the mapping, and what it is called.
NO_MAPPING = [
    pytest.param([WORD, WORD], "a list of 2", id="list"),
    pytest.param(WORD, "a text", id="text"),
    pytest.param(5, "a number", id="number"),
    pytest.param(True, "true", id="true"),
]
# What is read as nothing written, and a mapping.
TAKEN = [None, [], "", 0, False, {}, {"OWN_SETTING": "x"}]
# Where each of the two can be written, and the sentence that stands there.
PLACES = {
    "env": ("bot", "env", "bot 'lead': bots.lead.env — a mapping of names to values is needed: "),
    "secret_files": ("bot", "secret_files",
                     "bot 'lead': bots.lead.secret_files — a mapping of names to file paths is needed: "),
    "defaults": ("defaults", "secret_files",
                 "fleet defaults: fleet.defaults.secret_files — a mapping of names to file paths is needed: "),
}


def _write(fleet_dir, where, setting, value):
    file = fleet_dir / "fleet.yaml"
    document = yaml.safe_load(file.read_text())
    fleet = document["fleet"]
    (fleet["bots"]["lead"] if where == "bot" else fleet["defaults"])[setting] = value
    file.write_text(yaml.safe_dump(document, sort_keys=False))
    return file


def _run(fleet_dir, capsys, *args):
    rc = main(["--root", str(fleet_dir), "--json", *args])
    out = capsys.readouterr()
    assert WORD not in out.out + out.err
    return rc, json.loads(out.out)


@pytest.mark.parametrize("value, kind", NO_MAPPING)
@pytest.mark.parametrize("place", PLACES)
def test_explain_says_the_sentence(fleet_dir, capsys, place, value, kind):
    where, setting, said = PLACES[place]
    _write(fleet_dir, where, setting, value)
    rc, got = _run(fleet_dir, capsys, "config", "explain", "OWN_SETTING", "--bot", "lead")
    assert (rc, got["error"]["message"]) == (4, said + kind)


@pytest.mark.parametrize("value, kind", NO_MAPPING)
def test_explain_without_a_bot_reads_every_bot_and_says_it(fleet_dir, capsys, value, kind):
    _write(fleet_dir, "bot", "env", value)
    rc, got = _run(fleet_dir, capsys, "config", "explain", "OWN_SETTING")
    assert (rc, got["error"]["message"]) == (4, PLACES["env"][2] + kind)


@pytest.mark.parametrize("args", [("OWN_SETTING", "--bot", "worker-1"), ("bot.model", "--bot", "lead")],
                         ids=["another-bot", "a-field"])
def test_explain_answers_what_does_not_read_that_env(fleet_dir, capsys, args):
    _write(fleet_dir, "bot", "env", [WORD])
    rc, got = _run(fleet_dir, capsys, "config", "explain", *args)
    # The made-up name is declared nowhere, so it is not found; a field is answered.
    assert rc == (0 if args[0] == "bot.model" else 3), got


@pytest.mark.parametrize("value, kind", NO_MAPPING)
@pytest.mark.parametrize("place", PLACES)
def test_validate_says_the_sentence(fleet_dir, capsys, place, value, kind):
    where, setting, said = PLACES[place]
    _write(fleet_dir, where, setting, value)
    rc, got = _run(fleet_dir, capsys, "config", "validate")
    assert rc == 4
    if setting == "env":
        assert got["data"]["errors"] == [said + kind]
    else:  # it can't be loaded
        assert got["error"]["message"] == said + kind


@pytest.mark.parametrize("value, kind", NO_MAPPING)
@pytest.mark.parametrize("look", [(), ("--bot", "lead")], ids=["team", "one-bot"])
def test_the_runtime_look_says_the_sentence(fleet_dir, capsys, look, value, kind):
    _write(fleet_dir, "bot", "env", value)
    rc, got = _run(fleet_dir, capsys, "config", "validate", "--runtime", *look)
    assert (rc, got["error"]["message"]) == (4, PLACES["env"][2] + kind)


def test_the_runtime_look_names_each_bot_with_a_wrong_env(fleet_dir, capsys):
    file = _write(fleet_dir, "bot", "env", [WORD])
    document = yaml.safe_load(file.read_text())
    document["fleet"]["bots"]["worker-1"]["env"] = WORD
    file.write_text(yaml.safe_dump(document, sort_keys=False))
    rc, got = _run(fleet_dir, capsys, "config", "validate", "--runtime")
    assert (rc, got["error"]["message"].splitlines()) == (4, [
        PLACES["env"][2] + "a list of 1",
        "bot 'worker-1': bots.worker-1.env — a mapping of names to values is needed: a text"])


def test_the_runtime_look_at_another_bot_is_still_answered(fleet_dir, capsys):
    _write(fleet_dir, "bot", "env", [WORD])
    _, got = _run(fleet_dir, capsys, "config", "validate", "--runtime", "--bot", "worker-1")
    assert (got["data"]["mode"], got["data"]["bot"]) == ("runtime", "worker-1")


@pytest.mark.parametrize("value, kind", NO_MAPPING)
@pytest.mark.parametrize("place", PLACES)
def test_generate_says_the_sentence(staging_case, monkeypatch, caplog, place, value, kind):
    where, setting, said = PLACES[place]
    manifest = staging_case.paths.fleet_yaml
    document = yaml.safe_load(manifest.read_text())
    bot = next(iter(document["fleet"]["bots"]))
    (document["fleet"]["bots"][bot] if where == "bot" else document["fleet"].setdefault("defaults", {}))[setting] = value
    manifest.write_text(yaml.safe_dump(document, sort_keys=False))
    monkeypatch.delenv("PLANE_EMIT_DISABLED", raising=False)  # generate loads the fixture's .env into the process
    monkeypatch.setattr("claudlobby.commands.core._resolve_paths", lambda _args: staging_case.paths)
    caplog.set_level(logging.INFO)
    try:
        rc = cmd_generate(SimpleNamespace(bot=None, strict=False))
    except SystemExit as stopped:  # a team file that can't be loaded ends the command here
        rc = stopped.code
    assert rc == 1
    assert said.replace("lead", bot) + kind in caplog.text
    assert WORD not in caplog.text


@pytest.mark.parametrize("value, kind", NO_MAPPING)
@pytest.mark.parametrize("place", PLACES)
def test_an_update_refuses_to_render_with_the_sentence(staging_case, place, value, kind):
    where, setting, said = PLACES[place]
    manifest = staging_case.paths.fleet_yaml
    document = yaml.safe_load(manifest.read_text())
    bot = next(iter(document["fleet"]["bots"]))
    (document["fleet"]["bots"][bot] if where == "bot" else document["fleet"].setdefault("defaults", {}))[setting] = value
    manifest.write_text(yaml.safe_dump(document, sort_keys=False))
    # A plan that is refused, or a file that can't be loaded: the update stage prints either.
    with pytest.raises((PlanError, NoMappingError)) as refused:
        config_staging.render_git_configuration([staging_case.paths], revision=staging_case.paths.package.source_revision)
    assert said.replace("lead", bot) + kind in str(refused.value)
    assert WORD not in str(refused.value)


@pytest.mark.parametrize("value, kind", NO_MAPPING)
def test_composing_one_bot_never_leaves_the_env_out(fleet_dir, value, kind):
    fleet, _ = load_fleet(_write(fleet_dir, "bot", "env", value))
    with pytest.raises(ValueError) as refused:
        assert_bot_sources(fleet.bots["lead"], fleet)
    assert str(refused.value) == PLACES["env"][2] + kind


@pytest.mark.parametrize("value", [None, "private-sentinel"], ids=["right", "wrong"])
def test_diff_does_not_read_the_team_file(fleet_dir, capsys, value):
    before = _run(fleet_dir, capsys, "config", "diff")
    _write(fleet_dir, "bot", "env", value)
    _write(fleet_dir, "bot", "secret_files", value)
    assert _run(fleet_dir, capsys, "config", "diff") == before


@pytest.mark.parametrize("args", [("context", "show"), ("host", "credentials", "reconcile")],
                         ids=["context", "credentials"])
def test_another_command_runs_with_a_wrong_env(fleet_dir, capsys, args):
    _write(fleet_dir, "bot", "env", {"OWN_SETTING": "x"})
    rc_right, _ = _run(fleet_dir, capsys, *args)
    _write(fleet_dir, "bot", "env", [WORD])
    rc, got = _run(fleet_dir, capsys, *args)
    assert rc == rc_right, got
    assert got["error"] is None or got["error"]["code"] != "internal_error", got


@pytest.mark.parametrize("value", TAKEN, ids=repr)
@pytest.mark.parametrize("place", PLACES)
def test_a_form_that_works_is_still_taken(fleet_dir, capsys, place, value):
    where, setting, said = PLACES[place]
    _write(fleet_dir, where, setting, value)
    _rc, got = _run(fleet_dir, capsys, "config", "validate")
    assert not [error for error in got["data"]["errors"] if said in error]
    assert _run(fleet_dir, capsys, "config", "explain", "--bot", "lead")[1]["error"] is None


@pytest.mark.parametrize("entry", [{}, {WORD: "x"}], ids=["empty", "keys"])
@pytest.mark.parametrize("setting", ["env", "secret_files"])
def test_an_entry_that_is_a_mapping_is_named_without_its_keys(fleet_dir, capsys, setting, entry):
    _write(fleet_dir, "bot", setting, {"OWN_SETTING": entry})
    rc, got = _run(fleet_dir, capsys, "config", "validate")
    assert rc == 4
    assert got["data"]["errors"] == [f"bot 'lead': bots.lead.{setting}.OWN_SETTING — a text is needed: a mapping"]


@pytest.mark.parametrize("entry, kind", [
    ([WORD], "a list of 1"), (5, "a number"), (True, "true"), ({WORD: "x"}, "a mapping"),
], ids=["list", "number", "true", "mapping"])
def test_explain_says_which_secret_file_is_no_text(fleet_dir, capsys, entry, kind):
    _write(fleet_dir, "bot", "secret_files", {"OWN_SETTING": entry})
    rc, got = _run(fleet_dir, capsys, "config", "explain", "OWN_SETTING", "--bot", "lead")
    assert (rc, got["error"]["message"]) == (
        4, f"bot 'lead': bots.lead.secret_files.OWN_SETTING — a text is needed: {kind}")


@pytest.mark.parametrize("setting, entry", [
    *(("secret_files", empty) for empty in (None, 0, False, [], {})),
    *(("env", held) for held in (None, 5, [WORD], {WORD: "x"})),
], ids=repr)
def test_explain_answers_an_entry_as_it_did(fleet_dir, capsys, setting, entry):
    _write(fleet_dir, "bot", setting, {"OWN_SETTING": entry})
    rc, got = _run(fleet_dir, capsys, "config", "explain", "OWN_SETTING", "--bot", "lead")
    assert got["error"] is None and rc == 0, got


RECONCILE = ("host", "credentials", "reconcile")
# A `secret_files:` entry that holds something and is no text, and what it is called.
NO_TEXT = [pytest.param([WORD], "a list of 1", id="list"), pytest.param({WORD: "x"}, "a mapping", id="mapping"),
           pytest.param(5, "a number", id="number"), pytest.param(date(2026, 1, 2), "a date", id="date")]


@pytest.mark.parametrize("entry, kind", NO_TEXT)
@pytest.mark.parametrize("where", ["bot", "defaults"])
def test_reconcile_names_a_secret_file_that_is_no_text_as_validate_does(fleet_dir, capsys, where, entry, kind):
    file = _write(fleet_dir, where, "secret_files", {"OWN_SETTING": entry})
    written = file.read_bytes()
    rc, got = _run(fleet_dir, capsys, *RECONCILE)
    assert file.read_bytes() == written
    said = _run(fleet_dir, capsys, "config", "validate")[1]["data"]["errors"]
    assert said and all(line.endswith(f".secret_files.OWN_SETTING — a text is needed: {kind}") for line in said)
    assert (rc, got["error"]["code"], got["error"]["message"]) == (4, "conflict", "\n".join(said))


@pytest.mark.parametrize("entry", ["keys/own", None, "", 0, False, [], {}], ids=repr)
def test_reconcile_still_takes_an_entry_it_took(fleet_dir, capsys, entry):
    rc_without, _ = _run(fleet_dir, capsys, *RECONCILE)
    _write(fleet_dir, "bot", "secret_files", {"OWN_SETTING": entry})
    rc, got = _run(fleet_dir, capsys, *RECONCILE)
    assert rc == rc_without, got
    assert got["error"] is None or got["error"]["code"] != "internal_error", got
