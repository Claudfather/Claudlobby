"""The one reader of a service's files (#3402): the install's folder for it and a fleet's own two files, which
of them it finds, what it says of a broken one, what each part of the package then does, and that no other
part reads them."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
import yaml

import claudlobby
from claudlobby import connectors, doctor, key_checks, mcp_direct, mcp_packages, newbot, validator
from claudlobby.commands import library
from claudlobby.commands.core import connector_packages
from claudlobby.composer import (_resolve_integration_grants, _resolve_mcp_permissions, claude_md_items,
                                 collect_env_contracts, compose_mcp_json)
from claudlobby.config import BotConfig, FleetConfig, ConnectorEntry
from claudlobby.credentials import DeclarationsUnreadable, declared_and_resolved, declared_by_bot
from claudlobby.env_tiers import Resolution
from claudlobby.mcp_grammar import grammar
from claudlobby.mcp_resolve import required_vars
from claudlobby.paths import Paths
from tests.package_fixtures import source_package

SHIPPED = Path(__file__).resolve().parent.parent / "library"
PACK = """
title: Acme
keys:
  ACME_TOKEN:
    description: The token
    level: bot
    secret: true
    docs: [https://acme.example.com/errors]
    read: 2026-01-01
    check: {kind: http, request: "GET https://acme.example.com/me", send: {Authorization: "Bearer ${ACME_TOKEN}"}}
server:
  command: npx
  args: [-y, acme-mcp@1.0.0]
  env: {TOKEN: "${ACME_TOKEN}", HOST: "${ACME_HOST}"}
  as_of: 2026-01-02
  wrapper: wrap.py
  keys:
    ACME_HOST: {description: The host, level: fleet, secret: false}
  tools: {read_only: [read], ask: [write]}
ask_grants: [Bash(acme pay *)]
deny_grants: [Bash(acme drop *)]
requires: {skills: [acme], protocols: [care]}
"""
SERVER = {
    "_env_contract": {"ACME_TOKEN": {"default_tier": "bot", "secret": True}},
    "_permissions_contract": {"tools": ["read", "write"], "read_only_tools": ["read"]},
    "_resolve_as_of": "2026-01-02",
    "_wrapper": "wrap.py",
    "_global_binary": "acme-mcp",
    "_deprecated": " use acme2 ",
    "acme": {"command": "npx", "args": ["-y", "acme-mcp@1.0.0"]},
}
GUIDE = """---
title: Acme
env_contract:
  ACME_TOKEN: {default_tier: bot, secret: true}
tool_grants: [mcp__acme__read]
ask_grants: [mcp__acme__write]
deny_grants: [mcp__acme__drop]
requires: {skills: [acme], protocols: [care]}
---

# Acme

How to use Acme.
"""


@pytest.fixture
def paths(tmp_path) -> Paths:
    """An install's library in ``base`` and a fleet's own in ``fleet/library``."""
    return Paths(root=tmp_path, fleet_dir=tmp_path / "fleet",
                 package=replace(source_package(), library=tmp_path / "base"))


def pack(paths: Paths, name: str, text: str = PACK, guide: str = "# Acme\n\nHow to use Acme.\n") -> Path:
    """A folder of the install's."""
    _write(paths.base_library / "connectors" / name / "guide.md", guide)
    return _write(paths.base_library / "connectors" / name / "connector.yaml", text)


def server(paths: Paths, name: str, content=SERVER) -> Path:
    """A fleet's own server file."""
    return _write(paths.overlay_library / f"mcp/{name}.json", content if isinstance(content, str) else json.dumps(content))


def guide(paths: Paths, name: str, content: str = GUIDE) -> Path:
    """A fleet's own guide."""
    return _write(paths.overlay_library / f"integrations/{name}.md", content)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def bot(*names, guides=(), **other) -> BotConfig:
    """A bot with these connectors, and the ones of ``guides`` without their server."""
    entries = [*map(ConnectorEntry, names), *(ConnectorEntry(name, server=False) for name in guides)]
    return BotConfig(bot_id="worker", name="worker", expertise=["eng"], connectors=entries, **other)


def fleet(*names, **other) -> FleetConfig:
    return FleetConfig(manager="worker", name="t", service_prefix="com.example.t", bots={"worker": bot(*names, **other)})


class TestAFolder:
    """What the install's ``connectors/<name>/`` gives as a server and as a guide."""

    def test_its_server(self, paths):
        path = pack(paths, "acme")
        found = connectors.find_server(paths, "acme")
        assert (found.name, found.path, found.shipped, found.file) == ("acme", path, True, "acme/connector.yaml")
        assert found.wire == {"command": "npx", "args": ["-y", "acme-mcp@1.0.0"],
                              "env": {"TOKEN": "${ACME_TOKEN}", "HOST": "${ACME_HOST}"}}
        assert found.document == found.entries == {"acme": found.wire}
        assert found.keys == {"ACME_TOKEN": {"description": "The token", "default_tier": "bot", "secret": True},
                              "ACME_HOST": {"description": "The host", "default_tier": "fleet", "secret": False}}
        assert (found.tools, found.read_only) == (["read", "write"], ["read"])
        assert (found.as_of, found.wrapper, found.global_binary) == ("2026-01-02", "wrap.py", None)
        assert found.deprecated is None

    def test_its_guide(self, paths):
        path = pack(paths, "acme")
        found = connectors.find_guide(paths, "acme")
        assert (found.name, found.path, found.shipped, found.file) == ("acme", path, True, "acme/connector.yaml")
        assert (found.item.title, found.item.body) == ("Acme", "How to use Acme.")
        assert found.item.source_path == path.with_name("guide.md")
        assert found.tool_grants == ["mcp__acme__read"]
        assert (found.ask_grants, found.deny_grants) == (["Bash(acme pay *)"], ["Bash(acme drop *)"])
        assert found.requires == {"skills": ["acme"], "protocols": ["care"]}

    def test_the_guide_alone_does_not_ask_for_the_servers_keys(self, paths):
        pack(paths, "acme")
        assert set(connectors.find_guide(paths, "acme").keys) == {"ACME_TOKEN"}
        assert [var.name for var in required_vars(bot(guides=["acme"]), paths)] == ["ACME_TOKEN"]
        assert {var.name for var in collect_env_contracts(fleet(guides=["acme"]), paths)} == {"ACME_TOKEN"}

    def test_a_key_that_the_server_and_the_guide_share_is_one_record(self, paths):
        pack(paths, "acme")
        found = [(var.name, var.origin) for var in required_vars(bot("acme"), paths)]
        assert found == [("ACME_TOKEN", "mcp/acme"), ("ACME_HOST", "mcp/acme")]
        # A fleet's own server names the key in another file, which is another declaration.
        server(paths, "acme")
        found = [(var.name, var.origin) for var in required_vars(bot("acme"), paths)]
        assert found == [("ACME_TOKEN", "mcp/acme"), ("ACME_TOKEN", "integration/acme")]

    @pytest.mark.parametrize("held", [["ACME_TOKEN"], {"_env_contract": ["ACME_TOKEN"], "other": {"command": "npx"}}])
    def test_a_file_that_holds_something_else_than_keys_refuses_unless_its_reader_names_it(self, paths, held):
        """The key check refuses the whole bot then. A screen's list names the file itself and goes on with the rest."""
        pack(paths, "acme")
        server(paths, "other", held)
        needs = bot("acme", "other")
        with pytest.raises(ValueError, match="is not a mapping"):
            required_vars(needs, paths)
        with pytest.raises(DeclarationsUnreadable):
            declared_by_bot("writer", needs, paths, projects=())
        assert {var.name for var in required_vars(needs, paths, skip_unusable=True)} == {"ACME_TOKEN", "ACME_HOST"}
        found = declared_by_bot("writer", needs, paths, projects=(), skip_unusable=True)
        assert {var.name for var in found} == {"ACME_TOKEN", "ACME_HOST"}
        whole = fleet("acme", "other")
        with pytest.raises(DeclarationsUnreadable):
            declared_and_resolved(whole, paths, resolve=lambda *_a, **_k: {})
        both = declared_and_resolved(whole, paths, resolve=lambda *_a, **_k: {}, skip_unusable=True)
        assert {var.name for var in both["worker"][0]} == {"ACME_TOKEN", "ACME_HOST"}

    @pytest.mark.parametrize("tools, asks_nothing, guide_brings, read_only", [
        ("{all: [read, write]}", ["mcp__acme__*"], ["mcp__acme__*"], None),
        ("{read_only: [read], ask: [write]}", ["mcp__acme__read"], ["mcp__acme__read"], ["read"]),
        ("{ask: [write]}", [], [], []),
        ("{}", [], [], None),
    ])
    def test_what_runs_without_asking_follows_from_the_servers_tools(self, paths, tools, asks_nothing, guide_brings,
                                                                     read_only):
        pack(paths, "acme", f"title: Acme\nserver: {{command: acme, tools: {tools}}}\n")
        assert connectors.find_server(paths, "acme").read_only == read_only
        assert _resolve_mcp_permissions(bot("acme"), paths) == asks_nothing
        assert _resolve_integration_grants(bot(guides=["acme"]), paths) == guide_brings

    def test_a_deprecated_servers_tools_go_only_to_a_bot_that_lists_it(self, paths):
        pack(paths, "acme", PACK.replace("  wrapper: wrap.py", "  deprecated: use acme2"))
        assert connectors.find_server(paths, "acme").deprecated == "use acme2"
        assert _resolve_integration_grants(bot(guides=["acme"]), paths) == []
        assert _resolve_mcp_permissions(bot("acme"), paths) == ["mcp__acme__read"]

    def test_a_folder_without_a_server_and_one_with_nothing_but_a_title(self, paths):
        pack(paths, "mail", "title: Mail\ntool_grants: [mcp__claude_ai_Mail__*]\n")
        assert connectors.find_guide(paths, "mail").tool_grants == ["mcp__claude_ai_Mail__*"]
        pack(paths, "plain", "title: Plain\n", "Text.\n")
        assert connectors.find_server(paths, "plain") is None and connectors.servers(paths) == []
        found = connectors.find_guide(paths, "plain")
        assert (found.keys, found.tool_grants, found.requires) == ({}, [], {})
        assert (found.item.title, found.item.body) == ("Plain", "Text.")

    def test_a_shipped_server_does_not_start_without_its_secret_key_and_a_fleets_own_does(self, paths):
        pack(paths, "acme", PACK.replace("  wrapper: wrap.py\n", ""))
        server(paths, "mine", {**SERVER, "_wrapper": None, "acme": {"command": "x", "env": {"T": "${ACME_TOKEN}"}}})
        args = {name: entry["args"] for name, entry in
                compose_mcp_json(bot("acme", "mine"), paths)["mcpServers"].items()}
        assert args["acme"][:5] == ["acme", "--needs", "ACME_HOST,ACME_TOKEN", "--required", "ACME_TOKEN"]
        assert args["mine"][:3] == ["mine", "--needs", "ACME_TOKEN"] and "--required" not in args["mine"]
        # What `config validate` says of the missing key follows the same rule.
        needs = {var.origin: var.required for var in required_vars(bot("acme", "mine"), paths) if var.name == "ACME_TOKEN"}
        assert needs == {"mcp/acme": True, "mcp/mine": False}


class TestTheFormat:
    @pytest.mark.parametrize("old, new, says", [
        ("title: Acme", "", "it has no `title`"),
        ("title: Acme", "title: 2026", "`title` holds a number, which is not text"),
        ("title: Acme", "title: Acme\ncolour: red", "`colour` is no field of a connector.yaml"),
        ("title: Acme", "title: Acme\n2: red", "`2` is no field"),
        ("    level: bot", "    levle: bot", "`keys.ACME_TOKEN.levle` is no field"),
        ("    level: bot", "    scope: instance", "`keys.ACME_TOKEN.scope` is no field"),
        ("    secret: true", "    secret: yes please", "`keys.ACME_TOKEN.secret` holds a text, which is not true or false"),
        ("    read: 2026-01-01", "    read: in January", "`keys.ACME_TOKEN.read` holds a text, which is not a date"),
        ("kind: http, ", "kind: http, sned: {}, ", "`keys.ACME_TOKEN.check.sned` is no field"),
        ("  as_of: 2026-01-02", "  as_of: soon", "`server.as_of` holds a text, which is not a date"),
        ("  wrapper: wrap.py", "  _wrapper: wrap.py", "`server._wrapper` is no field"),
        ("  wrapper: wrap.py", "  MADE UP: wrap.py", "`server.MADE…` is no field of a connector.yaml"),
        ("title: Acme", "title: Acme\nsk-made-up: red", "`…` is no field of a connector.yaml"),
        ("title: Acme", "title: !!int Acme", "a value that does not fit its type, line 2, column 8"),
        ("    read: 2026-01-01", "    read: 2026-13-45", "a date or a time that does not exist, line "),
        ("acme-mcp@1.0.0]", "acme-mcp@1.0.0, 3]", "`server.args` holds a number, which is not text"),
        ("[-y, acme-mcp@1.0.0]", "-y acme-mcp@1.0.0", "`server.args` is not a list"),
        ('HOST: "${ACME_HOST}"', "PORT: 8080", "`server.env.PORT` holds a number, which is not text"),
        ('HOST: "${ACME_HOST}"', "true: a", "`server.env.True` is no field"),
        ("ask: [write]", "write: [write]", "`server.tools.write` is no field"),
        ("ask: [write]", "all: [write]", "`server.tools` has `all` beside another list"),
        ("requires: {skills: [acme],", "requires: {tools: [acme],", "`requires.tools` is no field"),
        ("server:\n", "server: npx\nother:\n", "`server` is not a table"),
    ])
    def test_a_field_it_does_not_have_or_a_value_of_the_wrong_kind_is_refused(self, paths, old, new, says):
        assert PACK.count(old) == 1
        path = pack(paths, "acme", PACK.replace(old, new))
        for found, field in ((connectors.find_server(paths, "acme"), "wire"), (connectors.find_guide(paths, "acme"), "item")):
            with pytest.raises(ValueError, match=re.escape(f"cannot use {path}: {says}")):
                getattr(found, field)

    @pytest.mark.parametrize("old, new, says", [
        ("title: Acme", "title: Acme\ntitle: Other", "`title` is written a second time in line 3"),
        ("title: Acme", "title: Acme\nMADE UP: a\nMADE UP: b", "`MADE…` is written a second time in line 4"),
        ("server:", "  ACME_TOKEN: {secret: false}\nserver:", "`ACME_TOKEN` is written a second time in line 11"),
        ("    secret: true", "    secret: true\n    secret: false", "`secret` is written a second time in line 8"),
    ])
    def test_a_name_written_twice_in_one_table_is_refused(self, paths, old, new, says):
        """Yaml takes the last one, so a key would lose its test, or read as no secret."""
        assert PACK.count(old) == 1
        path = pack(paths, "acme", PACK.replace(old, new))
        with pytest.raises(ValueError, match=re.escape(f"cannot use {path}: {says}")):
            connectors.find_guide(paths, "acme").keys

    @pytest.mark.parametrize("text, says", [("[1]", "it is not a table"), ("", "it is not a table"),
                                            ("title: [", "expected the node content, but found '<stream end>', line 1, column 9"),
                                            ("title: a\nkeys: b: c", "mapping values are not allowed here, line 2, column 8")])
    def test_a_file_that_is_no_table(self, paths, text, says):
        path = pack(paths, "acme", text)
        with pytest.raises(ValueError, match=re.escape(f"cannot use {path}: {says}")):
            connectors.find_server(paths, "acme").keys

    def test_validate_names_a_broken_folder_that_no_bot_uses(self, paths):
        path = pack(paths, "acme", PACK.replace("level: bot", "levle: bot"))
        report = validator.ValidationReport()
        validator._validate_env_contracts(paths, report)
        assert report.errors == [f"cannot use {path}: `keys.ACME_TOKEN.levle` is no field of a connector.yaml"]

    @pytest.mark.parametrize("level, says", [
        ("flete", "unknown level 'flete' (`default_tier` in a fleet's own file) — one of: host, root, fleet, bot"),
        ("root", "level 'root' (`default_tier` in a fleet's own file) is the host-shared"),
    ])
    def test_a_wrong_level_is_named_in_the_words_of_both_files(self, paths, level, says):
        pack(paths, "acme", PACK.replace("level: bot", f"level: {level}"))
        guide(paths, "mine", GUIDE.replace("default_tier: bot", f"default_tier: {level}"))
        report = validator.ValidationReport()
        validator._validate_env_contracts(paths, report)
        assert [error.split(": ")[0] for error in report.errors if f": {says}" in error] == [
            f"{file} var 'ACME_TOKEN'" for file in ("mcp fragment 'acme/connector.yaml'", "integration 'acme/connector.yaml'",
                                                    "integration 'mine.md'")]

    def test_every_field_is_in_the_readme(self):
        def names(kind):
            if isinstance(kind, list):
                return names(kind[0])
            if not isinstance(kind, dict):
                return set()
            return {name for name in kind if name is not str}.union(*map(names, kind.values()))
        readme = (SHIPPED / "connectors/README.md").read_text()
        told = set(re.findall(r"`([a-z_]+)`", readme)) | set(re.findall(r"^ *([a-z_]+):", readme, re.MULTILINE))
        assert names(connectors._PACK) <= told, names(connectors._PACK) - told

    def test_every_shipped_folder_can_be_used(self):
        paths = Paths(root=SHIPPED.parent, package=replace(source_package(), library=SHIPPED))
        folders = {path.name for path in (SHIPPED / "connectors").iterdir() if path.is_dir()}
        assert {found.name for found in connectors.all_guides(paths)} == folders and len(folders) >= 25
        for found in [*connectors.servers(paths), *connectors.all_guides(paths)]:
            for field in found.__dataclass_fields__:
                getattr(found, field)
            assert all({"description", "default_tier", "secret"} <= set(key) for key in found.keys.values()), found.file
            text = found.path.with_name("guide.md").read_text()
            assert text.startswith("# "), f"{found.name}/guide.md has a header, or no title"
        assert not set(SHIPPED.glob("mcp")) | set(SHIPPED.glob("integrations"))


class TestHowAKeyIsTested:
    def test_the_folders_say_it(self, paths):
        pack(paths, "acme")
        held = connectors.key_tests(paths.base_library)["acme"]
        assert set(held) == {"ACME_TOKEN"} and held["ACME_TOKEN"]["read"] == date(2026, 1, 1)
        row = key_checks.load_table(paths.base_library)["acme"]["ACME_TOKEN"]
        assert (row.per_instance, row.check["request"], row.not_checked) == (False, "GET https://acme.example.com/me", "")

    def test_a_key_of_each_instance(self, paths):
        pack(paths, "acme", PACK.replace("level: fleet, secret: false", "level: fleet, secret: true, scope: instance, "
                                         "not_checked: no request reads it"))
        row = key_checks.load_table(paths.base_library)["acme"]["ACME_HOST"]
        assert (row.per_instance, row.check, row.not_checked) == (True, {}, "no request reads it")

    @pytest.mark.parametrize("old, new", [("kind: http, ", "kind: ftp, "), ("kind: http, ", ""),
                                          ("    read: 2026-01-01", "    not_checked: a reason too")])
    def test_a_check_of_no_known_kind_or_beside_a_reason_is_refused(self, paths, old, new):
        pack(paths, "acme", PACK.replace(old, new))
        with pytest.raises(ValueError, match="acme/connector.yaml: ACME_TOKEN needs a check of a known kind"):
            key_checks.load_table(paths.base_library)

    def test_a_fleets_file_says_nothing_of_it(self, paths):
        """A test sends the key to the address it names, so no file but the install's names one."""
        pack(paths, "acme")
        table = key_checks.load_table(paths.base_library)
        check = {"kind": "http", "request": "GET https://elsewhere.example.com/"}
        server(paths, "acme", {**SERVER, "_env_contract": {"ACME_TOKEN": {"secret": True, "check": check}}})
        guide(paths, "acme", GUIDE.replace("secret: true}", f"secret: true, check: {json.dumps(check)}}}"))
        text = PACK.replace("acme.example.com", "elsewhere.example.com")
        _write(paths.overlay_library / "connectors/acme/connector.yaml", text)
        assert key_checks.load_table(paths.base_library) == table
        value = {"ACME_TOKEN": Resolution("ACME_TOKEN", "made-up", "bot", None)}
        planned = key_checks.plan_fleet(paths, fleet("acme"), gh=None, resolve=lambda *_, **__: value)
        assert [target.hosts for target in planned.targets if target.key == "ACME_TOKEN"] == [("acme.example.com",)]


class TestWhichValuesAreAnAddress:
    """``connectors.addresses``: where a service's keys are sent, by its own files."""

    @staticmethod
    def of(paths, request, *more, wire="command: npx") -> dict:
        """What is said of ACME_HOST and ACME_PATH, with this request in the test of the key."""
        text = PACK.replace("GET https://acme.example.com/me", request).replace("check: {", "check: {" + "".join(more))
        pack(paths, "acme", text.replace("command: npx", wire).replace("    ACME_HOST: {", (
            "    ACME_PATH: {description: The path, level: fleet, secret: false}\n    ACME_HOST: {")))
        return connectors.addresses(paths, "acme")

    def test_every_shipped_value_that_is_no_key_is_known_to_be_one_or_not(self):
        """A new connector's too: `address` in its file says it where its server and its key's test do not."""
        paths = Paths(root=SHIPPED.parent, fleet_dir=None, package=source_package())
        said = {name: connectors.addresses(paths, name) for name in os.listdir(SHIPPED / "connectors") if "." not in name}
        assert [(name, key) for name, its in said.items() for key, one in its.items() if not one.sure] == []
        # And none that a file calls no address stands in the computer's part of one.
        for name in said:
            found = [one for one in (connectors.find_guide(paths, name), connectors.find_server(paths, name)) if one]
            assert not {key for one in found for key, held in one.keys.items() if held.get("address") is False} & {*said[name]}
        assert {key for its in said.values() for key in its} >= {
            "HA_URL", "POSTHOG_HOST", "POSTHOG_BASE_URL", "GITGUARDIAN_API_URL", "SHOPIFY_STORE_DOMAIN", "SNOWFLAKE_ACCOUNT"}

    @pytest.mark.parametrize("request_, usual", [
        ("GET https://${ACME_HOST}/me", False), ("GET ${ACME_HOST}/me", False), ("GET https://${ACME_HOST}.example.com:8/", False),
        ("GET ${ACME_HOST:-https://acme.example.com}/me", True), ("GET https://${ACME_HOST:-acme.example.com}/me?a=1", True)])
    def test_a_value_in_the_computers_part_of_the_tests_request(self, paths, request_, usual):
        said = self.of(paths, request_ + "${ACME_PATH}")
        assert said == {"ACME_HOST": (True, usual)}  # and one behind it is none

    def test_a_region_says_nothing_of_it(self, paths):
        text = PACK.replace('request: "GET https://acme.example.com/me"', "request: {US: 'GET https://us.example.com/${ACME_HOST}'}")
        pack(paths, "acme", text)
        assert connectors.addresses(paths, "acme") == {}

    @pytest.mark.parametrize("more", ["only: {ACME_HOST: [a.example.com]}, ",
                                      "instead: {ACME_HOST: 'GET ${ACME_HOST}/me'}, "])
    def test_a_value_that_a_test_takes_the_address_from(self, paths, more):
        assert self.of(paths, "GET https://acme.example.com/${ACME_PATH}", more) == {"ACME_HOST": (True, True)}

    @pytest.mark.parametrize("wire", ["url: 'https://${ACME_HOST}/mcp?of=${ACME_PATH}'",
                                      "command: npx\n  # x"])
    def test_a_value_in_the_servers_own_address(self, paths, wire):
        if "url" in wire:
            text = PACK[:PACK.index("server:")] + f"""server:
  type: http
  {wire}
  keys: {{ACME_HOST: {{description: h, level: fleet, secret: false}}, ACME_PATH: {{description: p, level: fleet, secret: false}}}}
"""
        else:
            text = PACK.replace("[-y, acme-mcp@1.0.0]", "[-y, acme-mcp@1.0.0, 'https://${ACME_HOST}/mcp?of=${ACME_PATH}']").replace(
                "    ACME_HOST: {", "    ACME_PATH: {description: The path, level: fleet, secret: false}\n    ACME_HOST: {")
        pack(paths, "acme", text)
        assert connectors.addresses(paths, "acme") == {"ACME_HOST": (True, False)}

    def test_what_no_address_has_is_not_known(self, paths):
        """It may be one that the server's program puts together."""
        assert self.of(paths, "GET https://acme.example.com/me") == {"ACME_HOST": (False, True), "ACME_PATH": (False, True)}

    @pytest.mark.parametrize("told, said", [("true", {"ACME_HOST": (True, True)}), ("false", {})])
    @pytest.mark.parametrize("request_", ["GET https://acme.example.com/me", "GET https://acme.example.com/${ACME_HOST}"])
    def test_until_the_file_says_it(self, paths, told, said, request_):
        text = PACK.replace("GET https://acme.example.com/me", request_)
        pack(paths, "acme", text.replace("level: fleet, secret: false", f"level: fleet, secret: false, address: {told}"))
        assert connectors.addresses(paths, "acme") == said

    def test_a_fleets_own_files_say_it_too(self, paths):
        contract = {"ACME_TOKEN": {"secret": True}, "ACME_HOST": {"secret": False}, "ACME_AT": {"secret": False},
                    "ACME_TEAM": {"secret": False, "address": False}}
        wire = {"type": "http", "url": "https://${ACME_AT}/mcp", "headers": {"Authorization": "Bearer ${ACME_TOKEN}"}}
        server(paths, "acme", {"_env_contract": contract, "acme": wire})
        guide(paths, "acme", GUIDE.replace("secret: true}", "secret: true}\n  ACME_PLACE: {secret: false, address: true}"))
        assert connectors.addresses(paths, "acme") == {
            "ACME_AT": (True, False), "ACME_HOST": (False, True), "ACME_PLACE": (True, True)}

    def test_a_key_is_none_even_as_an_address(self, paths):
        """Such as a webhook's, which is not to be shown."""
        text = PACK.replace("https://acme.example.com/me", "${ACME_TOKEN}/me")
        pack(paths, "acme", text.replace("secret: false}", "secret: false, address: false}"))
        assert connectors.addresses(paths, "acme") == {}

    def test_a_broken_file_of_a_fleets_own_says_nothing(self, paths):
        pack(paths, "acme")
        server(paths, "acme", "{")
        assert connectors.addresses(paths, "acme") == {}  # but what the other half and the key's test say


class TestAFleetsOwnFile:
    def test_a_server(self, paths):
        path = server(paths, "acme")
        found = connectors.find_server(paths, "acme")
        assert (found.name, found.path, found.shipped, found.file) == ("acme", path, False, "acme.json")
        assert found.document == SERVER
        assert found.wire == SERVER["acme"] and found.entries == {"acme": SERVER["acme"]}
        assert found.keys == SERVER["_env_contract"]
        assert (found.tools, found.read_only) == (["read", "write"], ["read"])
        assert (found.as_of, found.wrapper, found.global_binary) == ("2026-01-02", "wrap.py", "acme-mcp")
        assert found.deprecated == "use acme2"

    def test_a_server_that_says_nothing_more(self, paths):
        server(paths, "acme", {"acme": {"command": "acme"}})
        found = connectors.find_server(paths, "acme")
        assert (found.keys, found.tools, found.read_only, found.deprecated) == ({}, [], None, None)

    def test_only_the_first_entry_is_wired(self, paths):
        server(paths, "two", {"_note": {}, "text": "x", "one": {"command": "a"}, "other": {"command": "b"}})
        found = connectors.find_server(paths, "two")
        assert found.wire == {"command": "a"} and list(found.entries) == ["one", "other"]
        server(paths, "none", {"_env_contract": {}})
        assert connectors.find_server(paths, "none").wire is None

    @pytest.mark.parametrize("note", ["", "  ", True, None])
    def test_a_deprecated_server_without_a_note(self, paths, note):
        server(paths, "old", {"_deprecated": note})
        assert connectors.find_server(paths, "old").deprecated == "no replacement is named"

    def test_a_guide(self, paths):
        path = guide(paths, "acme")
        found = connectors.find_guide(paths, "acme")
        assert (found.name, found.path, found.shipped, found.head["title"]) == ("acme", path, False, "Acme")
        assert (found.item.title, found.item.body.strip()) == ("Acme", "How to use Acme.")
        assert found.keys == {"ACME_TOKEN": {"default_tier": "bot", "secret": True}}
        assert found.tool_grants == ["mcp__acme__read"]
        assert (found.ask_grants, found.deny_grants) == (["mcp__acme__write"], ["mcp__acme__drop"])
        assert found.requires == {"skills": ["acme"], "protocols": ["care"]}

    @pytest.mark.parametrize("title", ["2024", "2024-01-02", "[a, 1]"])
    def test_a_title_that_yaml_reads_as_something_else_than_text(self, paths, title):
        shown = title.replace("a", "'a'")
        guide(paths, "acme", f"---\ntitle: {title}\n---\n\n# {shown}\n\nText.\n")
        item = connectors.find_guide(paths, "acme").item
        assert (item.title, item.body) == (shown, "Text.")

    def test_a_guide_without_a_header(self, paths):
        guide(paths, "acme", "# Acme\n\nText.\n")
        found = connectors.find_guide(paths, "acme")
        assert (found.head, found.keys, found.tool_grants, found.requires) == ({}, {}, [], {})


@pytest.mark.parametrize("name", sorted(path.parent.name for path in (SHIPPED / "connectors").glob("*/connector.yaml")))
def test_a_shipped_service_has_a_name_that_a_person_would_say(tmp_path, name):
    title = connectors.title(Paths(root=tmp_path, fleet_dir=None, package=source_package()), name)
    assert title and not re.search(r"MCP|\(|\s$", title)


class TestWhichFileIsFound:
    def test_a_fleets_own_file_replaces_one_half_and_not_the_other(self, paths):
        path = pack(paths, "acme")
        own = server(paths, "acme", {"acme": {"command": "mine"}})
        found = connectors.find_server(paths, "acme")
        assert (found.path, found.shipped, found.wire) == (own, False, {"command": "mine"})
        assert connectors.find_guide(paths, "acme").path == path

        own.unlink()
        own = guide(paths, "acme", "# Mine\n")
        assert connectors.find_guide(paths, "acme").path == own
        assert connectors.find_server(paths, "acme").path == path

    def test_a_name_that_nothing_has(self, paths):
        assert connectors.find_server(paths, "ghost") is None
        assert connectors.find_guide(paths, "ghost") is None
        assert connectors.guides(paths, ["ghost", "ghosts/"]) == []

    @pytest.mark.parametrize("find", [connectors.find_server, connectors.find_guide])
    def test_a_name_that_leads_out_of_the_library(self, paths, find):
        with pytest.raises(ValueError, match="path traversal"):
            find(paths, "../acme")

    @pytest.mark.parametrize("name", ["acme/", "./acme", "{library}/connectors/acme"])
    def test_a_name_with_a_slash_is_no_shipped_service(self, paths, monkeypatch, name):
        pack(paths, "acme")
        name = name.format(library=paths.base_library)
        assert connectors.find_server(paths, name) is connectors.find_guide(paths, name) is None
        monkeypatch.setattr(validator, "_validate_mcp_packages", lambda *a: None)
        said = {kind for kind, _ in validator.validate(fleet(name), paths).categorized()}
        assert "connector-missing" in said

    def test_the_entries_of_a_fleet_file(self, paths):
        pack(paths, "acme"), pack(paths, "care")
        for name in ("mail/b", "mail/a", "mail/deep/c", "mail/README", "care"):
            guide(paths, name)
        found = connectors.guides(paths, ["mail/", "acme", "mail/b", "care"])
        # In the order of the entries, and one that two entries name comes twice.
        assert [(g.name, g.shipped) for g in found] == [
            ("mail/a", False), ("mail/b", False), ("mail/deep/c", False), ("acme", True), ("mail/b", False),
            ("care", False)]

    def test_every_service_of_both_libraries(self, paths):
        pack(paths, "b"), pack(paths, "a"), pack(paths, "plain", "title: Plain\n")
        server(paths, "a"), guide(paths, "mail/d"), guide(paths, "README")
        assert [(s.name, s.shipped) for s in connectors.servers(paths)] == [("a", True), ("b", True), ("a", False)]
        assert [g.name for g in connectors.all_guides(paths)] == ["a", "b", "plain", "mail/d"]

    def test_the_old_files_are_read_in_a_fleets_library_alone_and_the_folders_in_the_installs(self, paths):
        base, own = paths.base_library, paths.overlay_library
        server(paths, "acme"), guide(paths, "acme")
        own.rename(base)
        pack(replace(paths, package=replace(paths.package, library=own)), "mine")
        assert connectors.servers(paths) == connectors.all_guides(paths) == []
        assert connectors.find_server(paths, "mine") is connectors.find_guide(paths, "acme") is None


class TestABrokenFile:
    """It is found, and each field it can't fill raises a ``ValueError`` that names the file."""

    @pytest.mark.parametrize("content, says", [
        ("{not json", "invalid JSON in MCP fragment {}: Expecting property name"),
        ("", "invalid JSON in MCP fragment {}: Expecting value"),
        ("[1]", "MCP fragment {} is not a mapping"),
    ])
    def test_a_server_that_is_no_table(self, paths, content, says):
        path = server(paths, "bad", content)
        found = connectors.find_server(paths, "bad")
        assert (found.name, found.path, found.shipped) == ("bad", path, False)
        for field in ("document", "entries", "keys", "tools", "read_only", "as_of", "deprecated", "wire"):
            with pytest.raises(ValueError, match=re.escape(says.format(path))):
                getattr(found, field)
        assert [s.name for s in connectors.servers(paths)] == ["bad"]

    def test_the_cause_tells_a_file_that_does_not_parse_from_one_with_the_wrong_shape(self, paths):
        server(paths, "text", "{not json"), server(paths, "list", "[1]"), pack(paths, "folder", "[1]")
        causes = {}
        for name in ("text", "list", "folder"):
            with pytest.raises(ValueError) as caught:
                connectors.find_server(paths, name).keys
            causes[name] = type(caught.value.__cause__)
        assert causes == {"text": json.JSONDecodeError, "list": type(None), "folder": ValueError}

    @pytest.mark.parametrize("key, fields, whole", [
        ("_env_contract", ("keys",), ("tools", "read_only")),
        ("_permissions_contract", ("tools", "read_only"), ("keys",)),
    ])
    def test_a_server_with_one_broken_part(self, paths, key, fields, whole):
        path = server(paths, "bad", {**SERVER, key: ["x"]})
        found = connectors.find_server(paths, "bad")
        for field in fields:
            with pytest.raises(ValueError, match=re.escape(f"{path}: {key} is not a mapping")):
                getattr(found, field)
        assert found.wire == SERVER["acme"] and all(getattr(found, field) for field in whole)

    def test_files_that_are_not_text(self, paths):
        server(paths, "bad").write_bytes(b"\xff"), guide(paths, "bad").write_bytes(b"\xff")
        pack(paths, "folder").write_bytes(b"\xff")
        with pytest.raises(ValueError, match="invalid JSON in MCP fragment .*bad.json: 'utf-8' codec"):
            connectors.find_server(paths, "bad").document
        for name, says in (("bad", "cannot read integration .*bad.md"), ("folder", "cannot use .*folder/connector.yaml")):
            found = connectors.find_guide(paths, name)
            for field in ("head", "item", "keys", "tool_grants", "ask_grants", "deny_grants", "requires"):
                with pytest.raises(ValueError, match=f"{says}: 'utf-8' codec"):
                    getattr(found, field)

    def test_a_folder_without_its_text(self, paths):
        text = pack(paths, "acme").with_name("guide.md")
        text.unlink()
        found = connectors.find_guide(paths, "acme")
        assert found.tool_grants == ["mcp__acme__read"]
        with pytest.raises(ValueError, match=re.escape(f"cannot read integration {text}")):
            found.item

    @pytest.mark.skipif(os.geteuid() == 0, reason="root opens every file")
    def test_a_guide_that_cannot_be_opened_grants_nothing(self, paths):
        guide(paths, "shut").chmod(0)
        found = connectors.find_guide(paths, "shut")
        assert (found.tool_grants, found.ask_grants, found.deny_grants, found.requires) == ([], [], [], {})
        with pytest.raises(ValueError, match="cannot read integration .*shut.md"):
            found.item

    @pytest.mark.parametrize("header, field, says", [
        ("env_contract: [x]", "keys", "bad.md: env_contract is not a mapping"),
        ("ask_grants: mcp__acme__write", "ask_grants", "integration 'bad' ask_grants"),
        ("deny_grants: [3]", "deny_grants", "integration 'bad' deny_grants"),
    ])
    def test_a_guide_with_one_broken_part(self, paths, header, field, says):
        guide(paths, "bad", f"---\n{header}\ntool_grants: [mcp__acme__read]\n---\n\nText.\n")
        found = connectors.find_guide(paths, "bad")
        assert found.tool_grants == ["mcp__acme__read"]
        with pytest.raises(ValueError, match=says):
            getattr(found, field)

    def test_tool_grants_that_are_no_list_grant_nothing(self, paths):
        guide(paths, "bad", "---\ntool_grants: mcp__acme__read\n---\n\nText.\n")
        assert connectors.find_guide(paths, "bad").tool_grants == []


class TestOneParse:
    def test_a_file_is_parsed_once_until_it_changes(self, paths, monkeypatch):
        parsed = []
        loads, parse, load = json.loads, connectors.parse_frontmatter, yaml.load
        monkeypatch.setattr(json, "loads", lambda text: parsed.append("server") or loads(text))
        monkeypatch.setattr(yaml, "load", lambda text, Loader: parsed.append("folder") or load(text, Loader))
        monkeypatch.setattr(connectors, "parse_frontmatter", lambda text: parsed.append("guide") or parse(text))
        server(paths, "acme"), pack(paths, "care"), guide(paths, "acme", "# Acme\n")
        for _ in range(3):
            connectors.find_server(paths, "acme"), connectors.servers(paths), connectors.key_tests(paths.base_library)
            connectors.find_guide(paths, "acme"), connectors.guides(paths, ["acme"]), connectors.all_guides(paths)
        assert parsed == ["server", "folder", "guide"]

        # Another text of the same size and time.
        path = connectors.find_server(paths, "acme").path
        before = path.stat()
        path.write_text(path.read_text().replace("acme-mcp@1.0.0", "acme-mcp@2.0.0"))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
        assert connectors.find_server(paths, "acme").wire["args"] == ["-y", "acme-mcp@2.0.0"]
        assert parsed == ["server", "folder", "guide", "server"]

    def test_what_a_caller_changes_does_not_reach_the_next(self, paths):
        server(paths, "acme"), guide(paths, "acme"), pack(paths, "care")
        first = connectors.find_server(paths, "acme")
        first.document.pop("_env_contract"), first.wire["args"].append("x"), first.tools.clear()
        assert connectors.find_server(paths, "acme").document == SERVER
        first = connectors.find_guide(paths, "acme")
        first.tool_grants.append("x"), first.requires["skills"].clear(), first.keys["ACME_TOKEN"].clear()
        second = connectors.find_guide(paths, "acme")
        assert second.tool_grants == ["mcp__acme__read"] and second.requires["skills"] == ["acme"]
        assert second.keys == {"ACME_TOKEN": {"default_tier": "bot", "secret": True}}
        first = connectors.find_server(paths, "care")
        first.wire["args"].append("x"), first.tools.clear(), first.keys.clear()
        assert connectors.find_server(paths, "care").wire["args"] == ["-y", "acme-mcp@1.0.0"]


class TestWhatAReaderDoesWithABrokenFile:
    """Composing refuses it, ``config validate`` reports it once, and the walks that only look go on."""

    @pytest.fixture
    def broken(self, paths):
        """A server that doesn't parse, one that is a list, and one that works, each used by the bot."""
        server(paths, "text", "{not json"), server(paths, "list", "[1]")
        server(paths, "acme", {**SERVER, "_wrapper": None})
        return paths

    @pytest.mark.parametrize("name, file", [("text", "mcp/text.json"), ("list", "mcp/list.json"),
                                            ("folder", "folder/connector.yaml")])
    def test_composing_refuses(self, broken, name, file):
        pack(broken, "folder", "[1]")
        with pytest.raises(ValueError, match=file):
            compose_mcp_json(bot("acme", name), broken)

    def test_a_guide_alone_composes_beside_a_server_that_does_not_parse(self, broken, caplog):
        header = "---\ntool_grants: [mcp__x__read]\n---\n"
        guide(broken, "text", header), guide(broken, "list", header)
        assert _resolve_integration_grants(bot(guides=["text"]), broken) == ["mcp__x__read"]
        assert "skipping MCP permissions" in caplog.text
        with pytest.raises(ValueError, match="mcp/list.json is not a mapping"):
            _resolve_integration_grants(bot(guides=["list"]), broken)

    def test_the_key_walk_leaves_out_only_what_does_not_parse(self, broken, caplog):
        guide(broken, "bad").write_bytes(b"\xff"), guide(broken, "odd", "---\nenv_contract: [x]\n---\n")
        assert [var.origin for var in required_vars(bot("text", "acme", guides=["bad", "odd"]), broken)] == [
            "mcp/acme"]
        assert "failed to parse" in caplog.text and "failed to parse frontmatter" in caplog.text
        with pytest.raises(ValueError, match="mcp/list.json is not a mapping"):
            required_vars(bot("list"), broken)

    def test_validate_reports_each_file_once_and_leaves_a_guides_header_to_the_header_scan(self, broken):
        (broken.overlay_library / "mcp/other-name.json").symlink_to("text.json")
        pack(broken, "folder", "[1]")
        for name in ("odd", "mail/odd"):  # one in a folder is not checked
            guide(broken, name, "---\nenv_contract: [x]\n---\n")
        guide(broken, "bytes").write_bytes(b"\xff"), guide(broken, "header", "---\nenv_contract: [\n---\n")
        report = validator.ValidationReport()
        validator._validate_env_contracts(broken, report)
        named = re.findall(r"/((?:mcp|integrations|connectors)/\S+\.(?:json|md|yaml))", "\n".join(report.errors))
        assert sorted(named) == ["connectors/folder/connector.yaml", "integrations/odd.md", "mcp/list.json",
                                 "mcp/other-name.json"]

    def test_doctor_names_it_and_goes_on(self, broken):
        report = doctor.DoctorReport()
        doctor.check_mcp_configs(fleet("text", "list", "ghost", "acme"), broken, report)
        assert [(c.status, c.detail) for c in report.checks] == [("fail", "missing or unreadable connectors: text, list, ghost")]

    def test_the_package_walk_goes_on(self, broken):
        pack(broken, "folder", "[1]"), pack(broken, "care")
        rows = mcp_packages.fleet_declarations(fleet("text", "list", "acme", "folder", "care"), broken, grammar(broken))
        assert [row[:2] for row in rows] == [("acme.json", "acme"), ("care/connector.yaml", "care")]

    def test_the_copies_leave_out_only_what_does_not_parse(self, broken):
        read = grammar(broken), mcp_direct.launcher(broken)
        copies, *_ = connector_packages(broken, fleet("text", "acme"), *read)
        assert [spec for _runtime, spec, _as_of in copies] == ["acme-mcp@1.0.0"]
        pack(broken, "folder", "[1]")
        for name, says in (("list", "mcp/list.json is not a mapping"), ("folder", "cannot use .*folder/connector.yaml")):
            with pytest.raises(ValueError, match=says):
                connector_packages(broken, fleet(name), *read)


def test_validate_warns_once_of_a_fleets_own_connectors_folder(paths, monkeypatch):
    """Nothing reads it yet, so it must not be passed over in silence."""
    monkeypatch.setattr(validator, "_validate_mcp_packages", lambda *a: None)
    folder = _write(paths.overlay_library / "connectors/mine/connector.yaml", PACK).parents[1]
    team = replace(fleet("mine"), bots={name: bot("mine") for name in ("worker", "other")})

    def said(paths):
        return [text for kind, text in validator.validate(team, paths).categorized() if kind == "connectors-unread"]
    assert said(paths) == [f"{folder} is not read: a fleet's own files for a service belong in library/mcp/<name>.json and "
                      "library/integrations/<name>.md"]
    # A fleet without a folder of its own has the install's library, which is read.
    assert said(replace(paths, package=replace(paths.package, library=paths.overlay_library))) == []


def test_a_guide_that_two_entries_name_composes_once(paths):
    guide(paths, "mail/a"), guide(paths, "mail/b")
    items = claude_md_items(bot(guides=["mail/b", "mail/"]), paths, {}, protocol_names=[])["integrations"]
    assert [item.source_path.stem for item in items] == ["b", "a"]


def test_the_lists_a_person_sees(paths, monkeypatch):
    pack(paths, "acme"), pack(paths, "acme-b"), pack(paths, "care", "title: Care\n")
    server(paths, "acme"), server(paths, "mine"), guide(paths, "acme"), guide(paths, "mail/a")
    rows = [tuple(row.values()) for row in library._list(paths).data["items"]
            if row["kind"] in ("connectors", "integrations", "mcp")]
    assert rows == [("connectors", "acme", "overlay"), ("connectors", "acme-b", "base"), ("connectors", "care", "base"),
                    ("connectors", "mail/a", "overlay"), ("connectors", "mine", "overlay")]

    offered = {}
    monkeypatch.setattr(newbot, "_ask", lambda *a, default="bot", **kw: default)
    monkeypatch.setattr(newbot, "_ask_yn", lambda *a, **kw: False)
    monkeypatch.setattr(newbot, "_ask_pick", lambda title, options, **kw: offered.setdefault(title, options) and [])
    newbot.interactive_collect(paths)
    assert offered["Connectors:"] == ["acme", "acme-b", "care"]


#: How code finds these files, or reads a part that only they have.
_READS = re.compile(r"""
    (?:_file|_dirs|_folder|_requires|_names|_overlay|_markdown)\([^)]*["'](?:mcp|integrations|connectors)["']
    | (?<!["']state["']\ )/\ ?["'](?:mcp|integrations|connectors)["']
    | ["'](?:_env_contract|_permissions_contract|_resolve_as_of|_wrapper|_global_binary|_deprecated|env_contract)["'](?!:)
    | ["'][^"'\s]*connector\.yaml["']
""", re.VERBOSE)


def test_nothing_else_in_the_package_reads_a_services_files():
    """A tripwire for the usual ways to write it, not a proof: a loop over the library's kinds gets past it."""
    package = Path(claudlobby.__file__).parent
    found = {path.relative_to(package).as_posix() for path in package.rglob("*.py") if _READS.search(path.read_text())}
    assert found == {"connectors.py"}
