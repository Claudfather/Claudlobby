"""The one reader of a service's two files (#3402): which file it finds, what it says of a broken one, what
each part of the package then does, and that no other part reads them."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path

import pytest

import claudlobby
from claudlobby import connectors, doctor, mcp_direct, mcp_packages, newbot, validator
from claudlobby.commands import library
from claudlobby.commands.core import connector_packages
from claudlobby.composer import _resolve_integration_grants, claude_md_items, compose_mcp_json
from claudlobby.config import BotConfig, FleetConfig, McpEntry
from claudlobby.mcp_grammar import grammar
from claudlobby.mcp_resolve import required_vars
from claudlobby.paths import Paths
from tests.package_fixtures import source_package

SERVER = {
    "_env_contract": {"ACME_TOKEN": {"default_tier": "bot"}},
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
  ACME_TOKEN: {default_tier: bot}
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


def server(paths: Paths, name: str, content=SERVER, *, own=False) -> Path:
    return _write(paths, own, f"mcp/{name}.json", content if isinstance(content, str) else json.dumps(content))


def guide(paths: Paths, name: str, content: str = GUIDE, *, own=False) -> Path:
    return _write(paths, own, f"integrations/{name}.md", content)


def _write(paths: Paths, own: bool, name: str, content: str) -> Path:
    path = (paths.overlay_library if own else paths.base_library) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


class TestWhatAFileHolds:
    def test_a_server(self, paths):
        path = server(paths, "acme")
        found = connectors.find_server(paths, "acme")
        assert (found.name, found.path, found.shipped) == ("acme", path, True)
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
        assert (found.name, found.path, found.head["title"]) == ("acme", path, "Acme")
        assert (found.item.title, found.item.body.strip()) == ("Acme", "How to use Acme.")
        assert found.keys == {"ACME_TOKEN": {"default_tier": "bot"}}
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


class TestWhichFileIsFound:
    def test_a_fleets_own_file_replaces_one_half_and_not_the_other(self, paths):
        server(paths, "acme"), guide(paths, "acme")
        own = server(paths, "acme", {"acme": {"command": "mine"}}, own=True)
        found = connectors.find_server(paths, "acme")
        assert (found.path, found.shipped, found.wire) == (own, False, {"command": "mine"})
        assert connectors.find_guide(paths, "acme").path.is_relative_to(paths.base_library)

        own = guide(paths, "acme", "# Mine\n", own=True)
        assert connectors.find_guide(paths, "acme").path == own

    def test_a_name_that_nothing_has(self, paths):
        assert connectors.find_server(paths, "ghost") is None
        assert connectors.find_guide(paths, "ghost") is None
        assert connectors.guides(paths, ["ghost", "ghosts/"]) == []

    def test_the_entries_of_a_fleet_file(self, paths):
        for name in ("acme", "mail/b", "mail/a", "mail/deep/c", "mail/README"):
            guide(paths, name)
        own = guide(paths, "mail/a", own=True)
        found = connectors.guides(paths, ["mail/", "acme", "mail/b"])
        # In the order of the entries, and one that two entries name comes twice.
        assert [g.name for g in found] == ["mail/a", "mail/b", "mail/deep/c", "acme", "mail/b"]
        assert found[0].path == own

    def test_every_file_of_both_libraries(self, paths):
        for name in ("b", "a"):
            server(paths, name), guide(paths, name)
        guide(paths, "mail/c"), guide(paths, "README")
        server(paths, "a", own=True), guide(paths, "mail/d", own=True)
        assert [(s.name, s.shipped) for s in connectors.servers(paths)] == [("a", True), ("b", True), ("a", False)]
        assert [g.name for g in connectors.all_guides(paths)] == ["a", "b", "mail/c", "mail/d"]

    def test_a_library_that_is_both_is_read_once(self, paths):
        paths = replace(paths, package=replace(paths.package, library=paths.overlay_library))
        server(paths, "acme"), guide(paths, "acme")
        assert len(connectors.servers(paths)) == len(connectors.all_guides(paths)) == 1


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
        assert (found.name, found.path, found.shipped) == ("bad", path, True)
        for field in ("document", "entries", "keys", "tools", "read_only", "as_of", "deprecated", "wire"):
            with pytest.raises(ValueError, match=re.escape(says.format(path))):
                getattr(found, field)
        assert [s.name for s in connectors.servers(paths)] == ["bad"]

    def test_the_cause_tells_a_file_that_does_not_parse_from_one_with_the_wrong_shape(self, paths):
        server(paths, "text", "{not json"), server(paths, "list", "[1]")
        causes = {}
        for name in ("text", "list"):
            with pytest.raises(ValueError) as caught:
                connectors.find_server(paths, name).keys
            causes[name] = type(caught.value.__cause__)
        assert causes == {"text": json.JSONDecodeError, "list": type(None)}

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
        with pytest.raises(ValueError, match="invalid JSON in MCP fragment .*bad.json: 'utf-8' codec"):
            connectors.find_server(paths, "bad").document
        found = connectors.find_guide(paths, "bad")
        for field in ("head", "item", "keys", "tool_grants", "ask_grants", "deny_grants", "requires"):
            with pytest.raises(ValueError, match="cannot read integration .*bad.md: 'utf-8' codec"):
                getattr(found, field)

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
        loads, parse = json.loads, connectors.parse_frontmatter
        monkeypatch.setattr(json, "loads", lambda text: parsed.append("server") or loads(text))
        monkeypatch.setattr(connectors, "parse_frontmatter", lambda text: parsed.append("guide") or parse(text))
        server(paths, "acme"), guide(paths, "acme")
        for _ in range(3):
            connectors.find_server(paths, "acme"), connectors.servers(paths)
            connectors.find_guide(paths, "acme"), connectors.guides(paths, ["acme"]), connectors.all_guides(paths)
        assert parsed == ["server", "guide"]

        # Another text of the same size and time.
        path = connectors.find_server(paths, "acme").path
        before = path.stat()
        path.write_text(path.read_text().replace("acme-mcp@1.0.0", "acme-mcp@2.0.0"))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
        assert connectors.find_server(paths, "acme").wire["args"] == ["-y", "acme-mcp@2.0.0"]
        assert parsed == ["server", "guide", "server"]

    def test_what_a_caller_changes_does_not_reach_the_next(self, paths):
        server(paths, "acme"), guide(paths, "acme")
        first = connectors.find_server(paths, "acme")
        first.document.pop("_env_contract"), first.wire["args"].append("x"), first.tools.clear()
        assert connectors.find_server(paths, "acme").document == SERVER
        first = connectors.find_guide(paths, "acme")
        first.tool_grants.append("x"), first.requires["skills"].clear(), first.keys["ACME_TOKEN"].clear()
        second = connectors.find_guide(paths, "acme")
        assert second.tool_grants == ["mcp__acme__read"] and second.requires["skills"] == ["acme"]
        assert second.keys == {"ACME_TOKEN": {"default_tier": "bot"}}


class TestWhatAReaderDoesWithABrokenFile:
    """Composing refuses it, ``config validate`` reports it once, and the walks that only look go on."""

    @pytest.fixture
    def broken(self, paths):
        """A server that doesn't parse, one that is a list, and one that works, each used by the bot."""
        server(paths, "text", "{not json"), server(paths, "list", "[1]")
        server(paths, "acme", {**SERVER, "_wrapper": None})
        return paths

    @staticmethod
    def fleet(*mcp, **other) -> FleetConfig:
        bot = BotConfig(bot_id="worker", name="worker", expertise=["eng"], mcp=[McpEntry(name=n) for n in mcp], **other)
        return FleetConfig(manager="worker", name="t", service_prefix="com.example.t", bots={"worker": bot})

    @pytest.mark.parametrize("name", ["text", "list"])
    def test_composing_refuses(self, broken, name):
        with pytest.raises(ValueError, match=f"mcp/{name}.json"):
            compose_mcp_json(self.fleet("acme", name).bots["worker"], broken)

    def test_a_guide_alone_composes_beside_a_server_that_does_not_parse(self, broken, caplog):
        header = "---\ntool_grants: [mcp__x__read]\n---\n"
        guide(broken, "text", header), guide(broken, "list", header)
        assert _resolve_integration_grants(self.fleet(integrations=["text"]).bots["worker"], broken) == ["mcp__x__read"]
        assert "skipping MCP permissions" in caplog.text
        with pytest.raises(ValueError, match="mcp/list.json is not a mapping"):
            _resolve_integration_grants(self.fleet(integrations=["list"]).bots["worker"], broken)

    def test_the_key_walk_leaves_out_only_what_does_not_parse(self, broken, caplog):
        guide(broken, "bad").write_bytes(b"\xff"), guide(broken, "odd", "---\nenv_contract: [x]\n---\n")
        bot = self.fleet("text", "acme", integrations=["bad", "odd"]).bots["worker"]
        assert [var.origin for var in required_vars(bot, broken)] == ["mcp/acme"]
        assert "failed to parse" in caplog.text and "failed to parse frontmatter" in caplog.text
        with pytest.raises(ValueError, match="mcp/list.json is not a mapping"):
            required_vars(self.fleet("list").bots["worker"], broken)

    def test_validate_reports_each_file_once_and_leaves_a_guides_header_to_the_header_scan(self, broken):
        (broken.base_library / "mcp/other-name.json").symlink_to("text.json")
        for name in ("odd", "mail/odd"):  # one in a folder is not checked
            guide(broken, name, "---\nenv_contract: [x]\n---\n")
        guide(broken, "bytes").write_bytes(b"\xff"), guide(broken, "header", "---\nenv_contract: [\n---\n")
        report = validator.ValidationReport()
        validator._validate_env_contracts(broken, report)
        named = re.findall(r"/((?:mcp|integrations)/\S+\.(?:json|md))", "\n".join(report.errors))
        assert sorted(named) == ["integrations/odd.md", "mcp/list.json", "mcp/other-name.json"]

    def test_doctor_names_it_and_goes_on(self, broken):
        report = doctor.DoctorReport()
        doctor.check_mcp_configs(self.fleet("text", "list", "ghost", "acme"), broken, report)
        assert [(c.status, c.detail) for c in report.checks] == [("fail", "missing fragments: text, list, ghost")]

    def test_the_package_walk_goes_on(self, broken):
        fleet = self.fleet("text", "list", "acme")
        assert [row[1] for row in mcp_packages.fleet_declarations(fleet, broken, grammar(broken))] == ["acme"]

    def test_the_copies_leave_out_only_what_does_not_parse(self, broken):
        read = grammar(broken), mcp_direct.launcher(broken)
        copies, *_ = connector_packages(broken, self.fleet("text", "acme"), *read)
        assert [spec for _runtime, spec, _as_of in copies] == ["acme-mcp@1.0.0"]
        with pytest.raises(ValueError, match="mcp/list.json is not a mapping"):
            connector_packages(broken, self.fleet("list"), *read)


def test_a_guide_that_two_entries_name_composes_once(paths):
    guide(paths, "mail/a"), guide(paths, "mail/b")
    bot = BotConfig(bot_id="worker", name="worker", expertise=["eng"], integrations=["mail/b", "mail/"])
    items = claude_md_items(bot, paths, {}, protocol_names=[])["integrations"]
    assert [item.source_path.stem for item in items] == ["b", "a"]


def test_the_lists_a_person_sees(paths, monkeypatch):
    server(paths, "acme"), server(paths, "acme-b"), server(paths, "acme", own=True), server(paths, "mine", own=True)
    guide(paths, "acme"), guide(paths, "care"), guide(paths, "acme", own=True), guide(paths, "mail/a", own=True)
    rows = [tuple(row.values()) for row in library._list(paths).data["items"] if row["kind"] in ("integrations", "mcp")]
    assert rows == [("integrations", "acme", "overlay"), ("integrations", "care", "base"),
                    ("integrations", "mail/a", "overlay"), ("mcp", "acme-b", "base"), ("mcp", "acme", "base")]

    offered = {}
    monkeypatch.setattr(newbot, "_ask", lambda *a, default="bot", **kw: default)
    monkeypatch.setattr(newbot, "_ask_yn", lambda *a, **kw: False)
    monkeypatch.setattr(newbot, "_ask_pick", lambda title, options, **kw: offered.setdefault(title, options) and [])
    newbot.interactive_collect(paths)
    assert offered["MCP servers:"] == ["acme", "acme-b"]


#: How code finds these files, or reads a part that only they have.
_READS = re.compile(r"""
    (?:_file|_dirs|_folder|_requires|_names|_overlay|_markdown)\([^)]*["'](?:mcp|integrations)["']
    | (?<!["']state["']\ )/\ ?["'](?:mcp|integrations)["']
    | ["'](?:_env_contract|_permissions_contract|_resolve_as_of|_wrapper|_global_binary|_deprecated|env_contract)["'](?!:)
""", re.VERBOSE)


def test_nothing_else_in_the_package_reads_a_services_files():
    """A tripwire for the usual ways to write it, not a proof: a loop over the library's kinds gets past it."""
    package = Path(claudlobby.__file__).parent
    found = {path.relative_to(package).as_posix() for path in package.rglob("*.py") if _READS.search(path.read_text())}
    assert found == {
        "connectors.py",
        "canary_fixture.py",  # leaves the folder empty when it copies the library
    }
