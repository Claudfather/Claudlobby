"""A fleet.yaml key that nothing reads is named, never silently dropped (#1807)."""
from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

import pytest
import yaml

from claudlobby import config
from claudlobby.config import load_fleet, unknown_fleet_keys
from claudlobby.validator import validate
from tests.conftest import make_paths

REPO = Path(__file__).resolve().parent.parent
SECRET = "made-up-value-that-is-never-printed"


def _lines(**fleet):
    return unknown_fleet_keys({"fleet": {"name": "f", **fleet}})


def _bot(**stanza):
    return {"bots": {"a": stanza}}


@pytest.mark.parametrize(("fleet", "where", "key", "near"), [
    ({"mision": SECRET}, "fleet", "mision", "mission"),
    ({"plugins": {"aditional": []}}, "fleet.plugins", "aditional", "additional"),
    ({"system_defaults": {"timer": False}}, "fleet.system_defaults", "timer", "timers"),
    ({"sweep": {"rpos": []}}, "fleet.sweep", "rpos", "repos"),
    ({"fleet_pulse": {"timeout": 60}}, "fleet.fleet_pulse", "timeout", "timeout_s"),
    ({"github": {"mention_allow_list": []}}, "fleet.github", "mention_allow_list", "mention_allowlist"),
    ({"teams": {"t": {"manger": "a"}}}, "fleet.teams.t", "manger", "manager"),
    ({"defaults": {"modle": SECRET}}, "fleet.defaults", "modle", "model"),
    ({"defaults": {"observability": {"pulse_intervall": 1}}},
     "fleet.defaults.observability", "pulse_intervall", "pulse_interval"),
    (_bot(permission_modes=SECRET), "fleet.bots.a", "permission_modes", "permission_mode"),
    (_bot(Model=SECRET), "fleet.bots.a", "Model", "model"),
    (_bot(telegram={"handel": SECRET}), "fleet.bots.a.telegram", "handel", "handle"),
    (_bot(sandbox={"enable": True}), "fleet.bots.a.sandbox", "enable", "enabled"),
    (_bot(tool_permissions={"denny": []}), "fleet.bots.a.tool_permissions", "denny", "deny"),
    (_bot(model_strategy={"escalate_too": "x"}), "fleet.bots.a.model_strategy", "escalate_too", "escalate_to"),
    (_bot(briefing={"slot": {}}), "fleet.bots.a.briefing", "slot", "slots"),
    (_bot(autonomous_runner={"skil": "x"}), "fleet.bots.a.autonomous_runner", "skil", "skill"),
    (_bot(autonomous_runner={"picker": {"lable": "x"}}),
     "fleet.bots.a.autonomous_runner.picker", "lable", "label"),
    (_bot(autonomous_runner={"bypass": {"block_onn": []}}),
     "fleet.bots.a.autonomous_runner.bypass", "block_onn", "block_on"),
])
def test_the_line_names_the_place_the_key_and_the_close_name_but_no_value(fleet, where, key, near):
    assert _lines(**fleet) == [f"{where}: unknown key '{key}' is ignored — did you mean '{near}'?"]


def test_no_name_is_suggested_when_none_is_really_close():
    assert _lines(**_bot(colour="blue")) == ["fleet.bots.a: unknown key 'colour' is ignored"]
    assert _lines(**_bot(effect="x")) == ["fleet.bots.a: unknown key 'effect' is ignored"]
    # YAML reads a bare `on:` as a boolean key: named, not a crash.
    assert _lines(**{"bots": {"a": {True: 1}}}) == ["fleet.bots.a: unknown key 'True' is ignored"]


def test_a_bot_only_key_under_defaults_is_named_as_not_passed_on():
    assert _lines(defaults={"env": {"A": SECRET}, "briefing": {"slot": 1}}) == [
        "fleet.defaults: 'env' is read on a bot only, so it is ignored here",
        "fleet.defaults: 'briefing' is read on a bot only, so it is ignored here",
    ]


def test_a_fleet_key_outside_fleet_is_named_and_other_top_level_keys_are_left_alone():
    doc = {"x-engineer-base": {"expertise": []}, "all-repos": ["r"], "defaults": {}, "fleet": {"name": "f"}}
    assert unknown_fleet_keys(doc) == ["'defaults:' is outside 'fleet:', so it is ignored"]


def test_maps_whose_keys_are_names_and_retired_keys_are_left_alone():
    bot = {"env": {"ANY": "1"}, "mounts": {"any": "/x"}, "secret_files": {"ANY": "p"},
           "scope": {"org": "o", "anything_shown_in_the_instructions": "y"},
           "model_strategy": {"explore": "m", "plan": "m", "general": "m"},
           "skill_overrides": {"any-skill": "off"}, "credential_sources": {"ANY": "B"},
           "git_credentials": {"any-org": "A"}, "hooks": {"Any": []}, "runtime": "claude",
           "mcp_direct_launch": True, "observability": {"reap_days": 3},
           "autonomous_runner": {"on_outcome": {"any": "x"}}}
    assert _lines(
        accounts={"any": "~/.x"}, plugins={"marketplaces": {"any": {}}}, workstreams={"odd": 1},
        defaults={"jobs": {"any-job": {"any": 1}}, "mcp_direct_launch": True}, **_bot(**bot),
    ) == []


@pytest.mark.parametrize("doc", [None, [], {}, {"fleet": None}, {"fleet": {"bots": []}},
                                 {"fleet": {"bots": {"a": None}, "teams": "x", "defaults": None}},
                                 {"fleet": {"bots": {"a": {"telegram": "x", "autonomous_runner": []}}}}])
def test_a_wrong_shape_is_left_to_the_parser(doc):
    assert unknown_fleet_keys(doc) == []


SHIPPED = [REPO / "fleet.yaml.example", REPO / "fleet.yaml.seed",
           REPO / "harness/fleet-canary/fixture/fleet.yaml.example",
           *sorted(REPO.glob("examples/teams/*/fleet.yaml"))]


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: str(p.relative_to(REPO)))
def test_no_shipped_fleet_file_is_named(path):
    assert unknown_fleet_keys(yaml.safe_load(path.read_text())) == []


def test_no_fleet_yaml_a_guide_shows_is_named():
    shown, named = 0, {}
    for guide in [REPO / "README.md", *REPO.glob("documentation/**/*.md"), *REPO.glob("templates/**/*.md")]:
        # A plan proposes keys that may never ship, and system.yaml is another file.
        if "plans" in guide.parts or guide.name == "system-yaml-schema.md":
            continue
        for block in re.findall(r"^([ \t]*)```ya?ml\n(.*?)^\1```", guide.read_text(), re.M | re.S):
            try:
                doc = yaml.safe_load(textwrap.dedent(block[1]))
            except yaml.YAMLError:
                continue
            if not isinstance(doc, dict) or not {"fleet", "bots", "defaults", "teams"} & set(doc):
                continue
            shown += 1
            if lines := unknown_fleet_keys(doc if "fleet" in doc else {"fleet": doc}):
                named[str(guide.relative_to(REPO))] = lines
    assert shown and not named, named


def test_validate_warns_and_the_fleet_still_loads(fleet_dir):
    path = fleet_dir / "fleet.yaml"
    doc = yaml.safe_load(path.read_text())
    next(iter(doc["fleet"]["bots"].values()))["permission_modes"] = SECRET
    path.write_text(yaml.safe_dump(doc))
    fleet, _ = load_fleet(path)
    report = validate(fleet, make_paths(fleet_dir))
    [(kind, line)] = [(kind, line) for kind, line in report.categorized() if "permission_modes" in line]
    assert kind == "unknown-key" and SECRET not in line and line in report.warnings
    assert not any("permission_modes" in error for error in report.errors)


def test_the_removed_bench_field_changes_nothing_validate_says(fleet_dir):
    path = fleet_dir / "fleet.yaml"

    def said(doc):
        path.write_text(yaml.safe_dump(doc))
        fleet, _ = load_fleet(path)
        assert fleet.unknown_keys == ()
        return validate(fleet, make_paths(fleet_dir)).categorized()

    doc = yaml.safe_load(path.read_text())
    before = said(doc)
    next(iter(doc["fleet"]["bots"].values()))["bench"] = True
    doc["fleet"].setdefault("defaults", {})["bench"] = True
    assert said(doc) == before


# Each key set, the parser that reads that mapping, and the name the mapping goes by there.
TIES = [
    ("_FLEET_KEYS", "_fleet_document", "fleet", {"github"}),  # fleet.github: the composer
    ("_TEAM_KEYS", "_fleet_document", "team_def", set()),
    ("_BOT_KEYS", "_coerce_bot _parse_auto_compact_window", "raw", set()),
    ("_DEFAULTS_KEYS", "_coerce_bot _parse_auto_compact_window", "defaults", {"jobs"}),  # composer
    ("_TELEGRAM_KEYS", "_coerce_bot", "tg_raw", set()),
    ("_PLUGINS_KEYS", "_coerce_plugins", "raw", set()),
    ("_MODEL_STRATEGY_KEYS", "_coerce_model_strategy", "raw", {"explore", "plan", "general"}),
    ("_SANDBOX_KEYS", "_coerce_sandbox", "raw", set()),
    ("_TOOL_PERMISSIONS_KEYS", "_coerce_tool_permissions", "raw", set()),
    ("_OBSERVABILITY_KEYS", "_coerce_observability", "raw", set()),
    ("_SWEEP_KEYS", "_coerce_sweep", "raw", set()),
    ("_FLEET_PULSE_KEYS", "_coerce_fleet_pulse", "raw", set()),
    ("_BRIEFING_KEYS", "_coerce_briefing", "raw", set()),
    ("_RUNNER_KEYS", "_coerce_autonomous_runner", "raw", set()),
    ("_PICKER_KEYS", "_coerce_autonomous_runner", "p", set()),
    ("_BYPASS_KEYS", "_coerce_autonomous_runner", "b", set()),
    ("_SYSTEM_DEFAULTS_KEYS", "_coerce_system_defaults", "raw", set()),
]
# The parsers' own readers: the first text they are given is a key of the mapping.
READERS = {"_bool", "_role_bool", "_str", "_tristate", "_select_bot_scalar", "_int"}


def _keys_read(function, mapping):
    """The keys ``function`` takes from ``mapping``: ``.get``, ``[...]``, ``in``, and the readers above."""
    def name_of(value):  # ``(raw or {}).get`` reads ``raw``
        return getattr(value.values[0] if isinstance(value, ast.BoolOp) else value, "id", "")

    for node in ast.walk(function):
        found = []
        if isinstance(node, ast.Call):
            if getattr(node.func, "attr", "") == "get" and name_of(node.func.value) == mapping:
                found = node.args[:1]
            elif mapping in ("raw", "defaults") and getattr(node.func, "id", "") in READERS:
                found = [a for a in node.args if isinstance(a, ast.Constant)][:1]
        elif isinstance(node, ast.Subscript) and getattr(node.value, "id", "") == mapping:
            found = [node.slice]
        elif isinstance(node, ast.Compare) and getattr(node.comparators[0], "id", "") == mapping:
            found = [node.left]
        yield from (a.value for a in found if isinstance(a, ast.Constant) and isinstance(a.value, str))


@pytest.mark.parametrize(("name", "parsers", "mapping", "elsewhere"), TIES, ids=[t[0] for t in TIES])
def test_each_key_set_is_what_its_parser_reads(name, parsers, mapping, elsewhere):
    tree = ast.parse(Path(config.__file__).read_text())
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    read = {key for parser in parsers.split() for key in _keys_read(functions[parser], mapping)} | elsewhere
    known = getattr(config, name)
    assert not read - known, f"{parsers} reads {sorted(read - known)}: add to config.{name}"
    assert not known - read, f"config.{name} lists {sorted(known - read)}, which {parsers} does not read"
