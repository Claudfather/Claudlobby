"""A fleet.yaml key that nothing reads is named, never silently dropped (#1807)."""
from __future__ import annotations

import ast
import datetime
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
    (_bot(brief={"on_strat": True}), "fleet.bots.a.brief", "on_strat", "on_start"),
    ({"defaults": {"brief": {"on_strat": True}}}, "fleet.defaults.brief", "on_strat", "on_start"),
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


SERVICES = {"connectors", "mcp", "integrations"}  # _connectors_of reads them from a bot and from the defaults
# Each key set, the parser that reads that mapping, and the name the mapping goes by there.
TIES = [
    ("_FLEET_KEYS", "_fleet_document", "fleet", {"github"}),  # fleet.github: the composer
    ("_TEAM_KEYS", "_fleet_document", "team_def", set()),
    ("_BOT_KEYS", "_coerce_bot _selected_cli _parse_auto_compact_window", "raw", SERVICES),
    ("_DEFAULTS_KEYS", "_coerce_bot _selected_cli _parse_auto_compact_window", "defaults", {"jobs", *SERVICES}),  # jobs: composer
    ("_TELEGRAM_KEYS", "_coerce_bot", "tg_raw", set()),
    ("_PLUGINS_KEYS", "_coerce_plugins", "raw", set()),
    ("_MODEL_STRATEGY_KEYS", "_coerce_model_strategy", "raw", {"explore", "plan", "general"}),
    ("_SANDBOX_KEYS", "_coerce_sandbox", "raw", set()),
    ("_TOOL_PERMISSIONS_KEYS", "_coerce_tool_permissions", "raw", set()),
    ("_OBSERVABILITY_KEYS", "_coerce_observability", "raw", set()),
    ("_SWEEP_KEYS", "_coerce_sweep", "raw", set()),
    ("_FLEET_PULSE_KEYS", "_coerce_fleet_pulse", "raw", set()),
    ("_BRIEFING_KEYS", "_coerce_briefing", "raw", set()),
    ("_BRIEF_KEYS", "_parse_brief", "raw", set()),
    ("_RUNNER_KEYS", "_coerce_autonomous_runner", "raw", set()),
    ("_PICKER_KEYS", "_coerce_autonomous_runner", "p", set()),
    ("_BYPASS_KEYS", "_coerce_autonomous_runner", "b", set()),
    ("_SYSTEM_DEFAULTS_KEYS", "_coerce_system_defaults", "raw", set()),
]
# The parsers' own readers: the first text they are given is a key of the mapping.
READERS = {"_bool", "_role_bool", "_str", "_tristate", "_select_bot_scalar", "_int"}


def _reads(function):
    """(mapping, key) for each key by name that ``function`` takes: ``.get``, ``[...]``, ``in``, and the
    readers above, which stand under ``"(reader)"``."""
    def name_of(value):  # ``(raw or {}).get`` reads ``raw``
        return getattr(value.values[0] if isinstance(value, ast.BoolOp) else value, "id", "")

    for node in ast.walk(function):
        mapping, found = "", []
        if isinstance(node, ast.Call):
            if getattr(node.func, "attr", "") == "get":
                mapping, found = name_of(node.func.value), node.args[:1]
            elif getattr(node.func, "id", "") in READERS:
                mapping, found = "(reader)", [a for a in node.args if isinstance(a, ast.Constant)][:1]
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            mapping, found = getattr(node.value, "id", ""), [node.slice]
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            mapping, found = getattr(node.comparators[0], "id", ""), [node.left]
        for key in found:
            if mapping and isinstance(key, ast.Constant) and isinstance(key.value, str) \
                    and re.fullmatch(r"\w+", key.value):
                yield mapping, key.value


def _keys_read(function, mapping):
    """The keys ``function`` takes from ``mapping``."""
    readers = ("(reader)",) if mapping in ("raw", "defaults") else ()
    return {key for name, key in _reads(function) if name in (mapping, *readers)}


def _functions(path):
    return {n.name: n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef)}


@pytest.mark.parametrize(("name", "parsers", "mapping", "elsewhere"), TIES, ids=[t[0] for t in TIES])
def test_each_key_set_is_what_its_parser_reads(name, parsers, mapping, elsewhere):
    functions = _functions(Path(config.__file__))
    read = {key for parser in parsers.split() for key in _keys_read(functions[parser], mapping)} | elsewhere
    known = getattr(config, name)
    assert not read - known, f"{parsers} reads {sorted(read - known)}: add to config.{name}"
    assert not known - read, f"config.{name} lists {sorted(known - read)}, which {parsers} does not read"


# A mapping that a parser reads by key names has a row in TIES, or stands in one of these.
NOT_CHECKED = {  # (parser, mapping): the words the guide's "Not checked" sentence names it by
    ("_coerce_scope", "raw"): "`scope`",
    ("_hook_key", "entry"): "`hooks`",
    ("_parse_mcp_list", "config"): "`mcp`",
    ("_parse_tools_list", "cfg"): "`tools`",
    ("parse_external_decls", "entry"): "`external_paths`",
    ("_fleet_document", "doc"): "top-level keys",
}
REFUSED = {  # the parser refuses a key it does not know
    ("_coerce_bot_system_defaults", "raw"), ("_parse_isolation", "raw"), ("_parse_github_app", "raw"),
    ("_merge_github_app", "merged"), ("_parse_projects", "entry"), ("_parse_projects", "origin"), ("_connectors_of", "more"),
    ("_github_line", "more"), ("_github_login", "raw"),
}
ELSEWHERE = {
    ("_connectors_of", "holder"),  # a bot or the defaults, which TIES has
    ("overruled_connectors", "fleet"), ("overruled_connectors", "holder"),  # the same two, and the file's fleet
    ("_coerce_bot", "tg_bot"), ("_coerce_bot", "tg_defaults"),  # telegram, which TIES has as tg_raw
    ("_fleet_document", "raw_system"), ("_fleet_document", "system_section"),  # system.yaml
    ("_load_system_defaults", "_cache"),  # not a mapping of a file
}


def test_every_mapping_the_parsers_read_is_checked_refused_or_named():
    functions = _functions(Path(config.__file__))
    for node in ast.parse(Path(config.__file__).read_text()).body:  # and the parsers it imports
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            other = _functions(Path(config.__file__).parent / f"{node.module}.py")
            functions.update({a.name: other[a.name] for a in node.names if a.name in other})
    reached, todo = set(), ["_fleet_document"]
    while todo:
        name = todo.pop()
        if name not in reached and name != "unknown_fleet_keys":
            reached.add(name)
            todo += [n.id for n in ast.walk(functions[name]) if isinstance(n, ast.Name) and n.id in functions]
    read = {(name, "raw" if mapping == "(reader)" else mapping)
            for name in reached for mapping, _ in _reads(functions[name])}
    tied = {(parser, mapping) for _, parsers, mapping, _ in TIES for parser in parsers.split()}
    listed = set(NOT_CHECKED) | REFUSED | ELSEWHERE
    assert not read - tied - listed, f"check the keys (TIES) or name the mapping: {sorted(read - tied - listed)}"
    assert not listed - read, f"listed here and no longer read: {sorted(listed - read)}"
    guide = (REPO / "documentation/fleet-yaml-schema.md").read_text()
    [sentence] = re.findall(r"`unknown-key`.*Not checked: (.*)", guide)
    assert not [words for words in NOT_CHECKED.values() if words not in sentence]


@pytest.mark.parametrize(("key", "said", "near"), [
    ("model two words", "model…", "model"),
    ("mode\nl", "mode…", "model"),
    ("effort\x1b[2J", "effort…", "effort"),
    ("x" * 50, "x" * 40 + "…", None),
    (datetime.datetime(2026, 1, 2, 3, 4), "2026-01-02…", None),
])
def test_a_key_that_is_no_plain_name_is_shown_cut(key, said, near):
    [line] = _lines(**{"bots": {"a": {key: 1}}})
    assert line == f"fleet.bots.a: unknown key '{said}' is ignored" + (f" — did you mean '{near}'?" if near else "")
    assert line.isprintable()


@pytest.mark.parametrize("key", [" model", "\x1b[2J", "{model}", ""])
def test_a_key_with_no_plain_start_is_not_shown(key):
    assert _lines(**{"bots": {"a": {key: 1}}}) == ["fleet.bots.a: a key that is not a name is ignored"]


def test_the_name_of_a_team_or_a_bot_is_shown_the_same_way():
    assert _lines(teams={"t one": {"manger": "a"}}, bots={"a two": {"modle": 1}}) == [
        "fleet.teams.t…: unknown key 'manger' is ignored — did you mean 'manager'?",
        "fleet.bots.a…: unknown key 'modle' is ignored — did you mean 'model'?",
    ]


@pytest.mark.parametrize(("parse", "said"), [
    (lambda key: config._parse_isolation(None, {key: True}, "a"), "exempt…"),
    (lambda key: config._parse_strict_mapping({key: 1}, "w", {"exempt": int}), "exempt…"),
    (lambda key: config._parse_github_app({key: 1}, where="w"), "exempt…"),
    (lambda key: config._coerce_bot_system_defaults({key: True}, "a"), "exempt…"),
], ids=["isolation", "strict_mapping", "github_app", "bot_system_defaults"])
def test_an_older_refusal_shows_a_key_the_same_way(parse, said):
    with pytest.raises(ValueError) as refused:
        parse("exempt two\nwords")
    message = str(refused.value)
    assert said in message and "two" not in message and message.isprintable()


def test_the_older_lines_show_a_key_the_same_way(fleet_dir):
    path = fleet_dir / "fleet.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["fleet"]["workstreams"] = {"max_active two": 1}
    path.write_text(yaml.safe_dump(doc))
    (fleet_dir / "projects.yaml").write_text(yaml.safe_dump({"projects": {"shop": {
        "title": "Shop", "repos": ["o/r"], "title two": 1, "validation": {"notes two": 1}}}}))
    fleet, _ = load_fleet(path)
    lines = [line for kind, line in validate(fleet, make_paths(fleet_dir)).categorized() if kind == "unknown-key"]
    assert len(lines) == 3 and not [line for line in lines if " two" in line]
    assert any("'max_active…'" in line and "max_active" in line.split("did you mean")[-1] for line in lines)
    assert any("unknown key 'title…'" in line for line in lines)
    assert any("unknown validation key 'notes…'" in line for line in lines)
