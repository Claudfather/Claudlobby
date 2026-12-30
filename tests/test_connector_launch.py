"""#3399, 1d and 1e: every local MCP server starts through one launcher.

`claudlobby/_runtime_scripts/connector-launch.py` is the command of every
composed `.mcp.json` entry that runs on the computer. The entry's arguments name
the server, the variables it reads (names only), the ones it cannot work
without, its fragment's global binary, and (1e) the day its pin was last
checked. At each start the launcher:

* starts nothing when a REQUIRED key is empty (not set, set empty, or the
  `${NAME}` Claude Code leaves when it cannot fill one), says why on stderr
  and records `connector_not_started` (critical);
* starts the server when a key it only NEEDS is empty, and records
  `connector_key_empty`;
* runs an npx server's exact pin from the copy `host cache warm` installs under
  `state/mcp/npm/`, else the fragment's global binary, else npx, and records a
  fall back to npx with its reason;
* with a date, runs the copy installed as of that day (an npm copy under
  `state/mcp/npm/<date>/`, a uv virtual environment under
  `state/mcp/uv/<date>/`), else npx or uvx given the same date, and records
  the fall back with its reason;
* replaces itself with the server: same process, same environment, the
  server's own exit status.

`host cache warm`, `host doctor` and the cache check ask this same file, so none
of them can disagree with what a bot runs. These tests drive the real file.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby import connectors
from claudlobby.commands.core import cmd_warm_cache
from tests.conftest import (
    SubprocessRecorder,
    connector_launcher,
    constructed_env,
    equip_bot_with_mcp,
    equip_grammar,
    launched,
    load_test_fleet,
    make_paths,
    shipped_servers,
    warm_cache_args,
    write_bot_mcp,
    write_npm_package,
)

REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "claudlobby" / "_runtime_scripts" / "connector-launch.py"
CHECKER = REPO / "claudlobby" / "_runtime_scripts" / "check-npx-cache.sh"

SPEC = "@scope/demo-mcp@1.2.3"
BARE = "@scope/demo-mcp"
VERSION = "1.2.3"
NPX = {"command": "npx", "args": ["-y", SPEC, "--flag"], "env": {"TOKEN": "${TOKEN}"}}

# 1e: a dated uvx pin, and the date both are installed as of.
AS_OF = "2026-05-09"
CUTOFF = "2026-05-09T23:59:59Z"
UV_SPEC = "demo-uv==1.0.0"
UV_BARE = "demo-uv"
UV_VERSION = "1.0.0"
UVX = {"command": "uvx", "args": ["--from", UV_SPEC, UV_BARE, "--flag"]}


@pytest.fixture(autouse=True)
def _equip_grammar(fleet_dir):
    """Composition and warm-cache load the package grammar through a door that
    refuses rather than falling back, so the fixture root carries the real file."""
    equip_grammar(fleet_dir)


@pytest.fixture
def launch():
    return connector_launcher()


@pytest.fixture
def g(launch):
    grammar = launch._load_grammar()
    assert grammar is not None
    return grammar


def _package_dir(root: Path, bare: str = BARE, version: str = VERSION, as_of: str = "") -> Path:
    return connector_launcher().package_dir(root, bare, version, as_of)


def _uv_copy_dir(root: Path, as_of: str = AS_OF) -> Path:
    return connector_launcher().copy_dir(root, "uvx", UV_BARE, UV_VERSION, as_of)


#: The command a uv copy holds: records how it was run, in place of a server.
_UV_SERVER = """import json, os, sys
with open(os.environ["SERVER_OUT"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "pid": os.getpid(), "script": sys.argv[0],
               "env": {k: os.environ.get(k) for k in ("KEEP", "TOKEN", "HA_URL")}}, fh)
"""


def _write_uv_copy(copy: Path, *, entry: str | None = UV_BARE, python: Path | None = None) -> Path:
    """Lay out a uv copy as `uv venv` and `uv pip install` leave one: its
    `pyvenv.cfg`, `bin/python` linked to a Python, and (unless ``entry`` is
    None) the command's script, whose shebang names the temporary directory it
    was built in. The Python is a stand-in that runs this test's interpreter;
    ``python`` names another link target instead, which need not exist (a
    Python uv has since removed). Returns the script's path."""
    bin_dir = copy / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (copy / "pyvenv.cfg").write_text("home = /managed/python/bin\nrelocatable = true\n")
    if python is None:
        python = copy / ".stand-in-python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
    link = bin_dir / "python"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(python)
    script = bin_dir / (entry or UV_BARE)
    if entry is not None:
        script.write_text(f"#!/tmp/.{UV_BARE}@{UV_VERSION}.build/venv/bin/python\n" + _UV_SERVER)
    return script


def _write_package(pkg_dir: Path, **kw) -> Path:
    kw.setdefault("name", BARE)
    return write_npm_package(pkg_dir, version=VERSION, **kw)


def _compose(fleet_dir: Path, bot: str = "lead") -> dict:
    from claudlobby.composer import compose_mcp_json

    fleet = load_test_fleet(fleet_dir)
    return compose_mcp_json(fleet.bots[bot], make_paths(fleet_dir))["mcpServers"]


def _write_composed(fleet_dir: Path, bot: str = "lead") -> Path:
    """Compose a bot's `.mcp.json` into its runtime dir, where a bot reads it."""
    paths = make_paths(fleet_dir)
    target = paths.bot_runtime(bot) / ".mcp.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"mcpServers": _compose(fleet_dir, bot)}))
    return target


def _shipped_as_of(name: str) -> str:
    """A shipped server's date, read from the library, so a pin move that
    moves its date (1e) needs no edit here."""
    return shipped_servers()[name].as_of


def _equip_dated(fleet_dir: Path, servers: dict[str, dict], as_of: str = AS_OF) -> None:
    """A fleet's own fragment per server, each dated, equipped on the lead bot."""
    for name, server in servers.items():
        (fleet_dir / "library" / "mcp" / f"{name}.json").write_text(
            json.dumps({name: server, "_resolve_as_of": as_of}))
    equip_bot_with_mcp(fleet_dir, dict.fromkeys(servers))


def test_update_selection_rechecks_the_pinned_copy_without_warming(fleet_dir, monkeypatch):
    from claudlobby import mcp_direct
    from claudlobby.config_evidence import _connector_digest, verify_connector_selection
    from claudlobby.config_plan import ConfigInputChanged, ConfigPlanBuilder
    from claudlobby.paths import Paths
    from tests.package_fixtures import git_package

    package = git_package(fleet_dir)
    paths = Paths(root=fleet_dir, package=package)
    server = launched("demo", "npx", "-y", SPEC, as_of=AS_OF)
    server["command"] = str(package.runtime_native / "connector-launch.py")
    data = json.dumps({"mcpServers": {"demo": server}}).encode()
    monkeypatch.setattr(mcp_direct, "install_copy", lambda *_a, **_kw: pytest.fail("unexpected install"))
    directory = _package_dir(fleet_dir, as_of=AS_OF)
    key = "team/lead"
    assert _connector_digest(paths, [(key, data)], {}) is None
    assert not directory.exists()
    script = write_npm_package(directory, name=BARE)
    choice = _connector_digest(paths, [(key, data)], {})
    assert choice
    bot = paths.bot_runtime("lead")
    builder = ConfigPlanBuilder(fleet_dir, effects={"bot_paths": {key: [str(bot)]},
                                                   "settings_proof": {"connectors": choice}})
    builder.file(bot / ".mcp.json", data)
    rendered = builder.freeze(package.source_revision)
    verify_connector_selection(rendered, package)
    script.unlink()
    with pytest.raises(ConfigInputChanged, match="connector launch"):
        verify_connector_selection(rendered, package)
    assert not script.exists()


# --- what the composer writes ------------------------------------------------


class TestTheComposerWrapsEveryLocalServer:
    def test_a_shipped_fragment_requires_its_secret_key(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["slack"]))
        server = _compose(fleet_dir)["slack"]
        assert server["command"] == str(
            make_paths(fleet_dir).package.runtime_native / "connector-launch.py"
        )
        assert server["args"] == [
            "slack", "--needs", "SLACK_TOKEN", "--required", "SLACK_TOKEN",
            "--as-of", _shipped_as_of("slack"), "--",
            "npx", "-y", "slack-mcp-server@1.2.3", "--transport", "stdio",
        ]
        assert server["env"]["SLACK_MCP_XOXP_TOKEN"] == "${SLACK_TOKEN}", "env is unchanged"

    def test_only_the_secret_keys_of_a_shipped_fragment_are_required(self, fleet_dir: Path):
        # Home Assistant reads a URL (not secret) and a token (secret).
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["homeassistant"]))
        args = _compose(fleet_dir)["homeassistant"]["args"]
        assert args[:8] == [
            "homeassistant", "--needs", "HA_TOKEN,HA_URL", "--required", "HA_TOKEN",
            "--as-of", _shipped_as_of("homeassistant"), "--",
        ]
        assert args[8:] == ["uvx", "--from", "hass-mcp==0.6.0", "hass-mcp"]

    def test_a_fleets_own_fragment_names_its_keys_but_requires_none(self, fleet_dir: Path):
        # A fleet's own fragment may declare a key it does not need, so an empty
        # one is reported and the server still starts.
        server = {"command": "python3", "args": ["${FLEET_ROOT}/backend.py"],
                  "env": {"TOKEN": "${TOKEN}"}}
        equip_bot_with_mcp(fleet_dir, {"mine": server})
        (fleet_dir / "library" / "mcp" / "mine.json").write_text(json.dumps(
            {"mine": server, "_env_contract": {"TOKEN": {"secret": True}}}
        ))
        args = _compose(fleet_dir)["mine"]["args"]
        # FLEET_ROOT is no operator key, so it is not named.
        assert args == ["mine", "--needs", "TOKEN", "--", "python3", "${FLEET_ROOT}/backend.py"]

    def test_a_marked_fake_key_never_reaches_the_composed_file(self, fleet_dir: Path, monkeypatch):
        # The entry names keys; values stay in the session's environment.
        monkeypatch.setenv("SLACK_TOKEN", "xoxp-MARKED-FAKE-KEY")
        (fleet_dir / ".env").write_text("SLACK_TOKEN=xoxp-MARKED-FAKE-KEY\n")
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["slack"]))
        composed = json.dumps(_compose(fleet_dir))
        assert "MARKED-FAKE" not in composed
        assert "SLACK_TOKEN" in composed, "positive control: the name is there"

    def test_a_server_reached_by_address_is_written_as_it_is(self, fleet_dir: Path):
        remote = {"type": "http", "url": "https://example.invalid/mcp",
                  "headers": {"Authorization": "Bearer ${TOKEN}"}}
        equip_bot_with_mcp(fleet_dir, {"remote": remote})
        assert _compose(fleet_dir)["remote"] == remote

    def test_the_launcher_reads_back_exactly_what_the_composer_wrote(self, fleet_dir: Path, launch):
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["homeassistant"]))
        server = _compose(fleet_dir)["homeassistant"]
        assert launch.parse(server["args"]) == launch.Entry(
            "homeassistant", ("HA_TOKEN", "HA_URL"), ("HA_TOKEN",), "",
            "uvx", ("--from", "hass-mcp==0.6.0", "hass-mcp"), _shipped_as_of("homeassistant"), "",
        )

    def test_no_server_starts_any_other_way(self, fleet_dir: Path):
        # Every shipped server with a command, composed: each goes through the launcher.
        local = [name for name, server in shipped_servers().items() if server.wire.get("command")]
        assert len(local) >= 10, local  # a negative that asserts nothing is no evidence
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(local))
        composed = _compose(fleet_dir)
        assert sorted(composed) == local
        for name, server in composed.items():
            assert Path(server["command"]).name == "connector-launch.py", name
            assert server["args"][0] == name and "--" in server["args"], name


class TestTheComposerDatesEachLocalServer:
    """1e: the entry carries its server's date, beside --needs, so
    the launcher starts the copy installed as of that day. A dated entry names
    no global binary: a dated server never runs one."""

    def test_every_dated_shipped_fragment_composes_its_date(self, fleet_dir: Path):
        dated = {name: server.as_of for name, server in shipped_servers().items() if server.as_of}
        assert len(dated) >= 12, dated  # a negative that asserts nothing is no evidence
        # The fixture fleet's own github.json (`gh mcp`) would shadow the shipped one.
        (fleet_dir / "library" / "mcp" / "github.json").unlink()
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(dated))
        composed = _compose(fleet_dir)
        for name, as_of in dated.items():
            args = composed[name]["args"]
            before = args[:args.index("--")]
            assert "--as-of" in before and before[before.index("--as-of") + 1] == as_of, (
                name, args)
            assert "--binary" not in before, (name, args)

    def test_a_dated_fragments_global_binary_is_not_composed(self, fleet_dir: Path):
        """Undated, the same fragment composes `--binary` (the npx swap test in
        `test_mcp_package_grammar.py`), so this is the date's doing."""
        (fleet_dir / "library" / "mcp" / "demo.json").write_text(json.dumps(
            {"demo": NPX, "_resolve_as_of": AS_OF, "_global_binary": "demo-mcp"}))
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["demo"]))
        args = _compose(fleet_dir)["demo"]["args"]
        assert "--as-of" in args and "--binary" not in args, args

    def test_a_fleets_own_fragment_with_no_date_composes_as_before(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX, "uvdemo": UVX})
        composed = _compose(fleet_dir)
        for name in ("demo", "uvdemo"):
            assert "--as-of" not in composed[name]["args"], composed[name]["args"]

    def test_a_fleets_own_dated_fragment_composes_its_date(self, fleet_dir: Path, launch):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        entry = launch.parse(_compose(fleet_dir)["uvdemo"]["args"])
        assert entry.as_of == AS_OF and entry.command == "uvx"

    def test_a_date_that_is_not_one_is_left_out_and_said(self, fleet_dir: Path, caplog):
        _equip_dated(fleet_dir, {"demo": NPX}, as_of="2026-02-30")
        with caplog.at_level(logging.WARNING):
            args = _compose(fleet_dir)["demo"]["args"]
        assert "--as-of" not in args, "the launcher would refuse the entry"
        assert "_resolve_as_of '2026-02-30' is not a YYYY-MM-DD date" in caplog.text

    def test_only_npx_and_uvx_carry_a_date(self, fleet_dir: Path):
        # Nothing else resolves a package, so a date would mean nothing.
        _equip_dated(fleet_dir, {"mine": {"command": "python3", "args": ["server.py"]}})
        assert _compose(fleet_dir)["mine"]["args"] == ["mine", "--", "python3", "server.py"]


class TestEveryShippedLocalServerIsPinnedAndDated:
    """1e's library rule: each shipped fragment whose server npx or uvx fetches
    names an exact pin a copy can run from, and the day that pin was last
    checked. Moving a pin moves its date with it."""

    @staticmethod
    def lacks(wire: dict, as_of, launch, g) -> list[str]:
        out = []
        if wire.get("command") in g.WARM_RUNTIMES:
            # Any date will do here: it asks only whether the pin has a copy.
            if launch.copy_pin(g, wire["command"], wire.get("args", []), "2000-01-01") is None:
                out.append("no exact pin a copy can run from")
            if not launch.is_date(as_of):
                out.append("no date")
        return out

    SHIPPED = {name: server for name, server in shipped_servers().items() if server.wire.get("command") in ("npx", "uvx")}

    def test_the_sweep_sees_the_shipped_servers(self):
        assert len(self.SHIPPED) >= 15, self.SHIPPED
        # The GitHub App's server starts inside its token wrapper (`wrapper`),
        # and gws had no pin before 1e: both are swept, not skipped.
        assert {"github-app", "gws"} <= set(self.SHIPPED), self.SHIPPED

    @pytest.mark.parametrize("name", SHIPPED)
    def test_each_has_an_exact_pin_and_a_date(self, name, launch, g):
        assert self.lacks(self.SHIPPED[name].wire, self.SHIPPED[name].as_of, launch, g) == []

    def test_servers_that_name_one_pin_carry_one_date(self, launch, g):
        """A copy is per pin and date, so two dates on one pin install the
        package twice. `github-app` starts the GitHub server from `github`'s
        copy, so this holds those two together too."""
        dates: dict[tuple[str, str], dict[str, object]] = {}
        for name, server in self.SHIPPED.items():
            pin = launch.copy_pin(g, server.wire["command"], server.wire.get("args", []), "2000-01-01")
            if pin is not None:
                dates.setdefault((server.wire["command"], pin[0]), {})[name] = server.as_of
        shared = {pin: by for pin, by in dates.items() if len(by) > 1}
        # Positive controls: pins that more than one shipped server names.
        assert {("npx", GH_SPEC), ("npx", "mcp-remote@0.1.38")} <= set(shared), shared
        assert {pin: by for pin, by in shared.items() if len(set(by.values())) > 1} == {}

    @pytest.mark.parametrize("command, args, as_of, lacking", [
        ("npx", ["-y", "pkg@1.0.0"], None, ["no date"]),
        ("npx", ["-y", "pkg"], AS_OF, ["no exact pin a copy can run from"]),
        ("uvx", ["pkg", "--x"], AS_OF, ["no exact pin a copy can run from"]),
        ("uvx", ["--from", "pkg>=1", "pkg"], AS_OF, ["no exact pin a copy can run from"]),
        ("uvx", ["--from", "pkg==1.0", "pkg"], "2026-5-9", ["no date"]),
        ("uvx", ["--from", "pkg==1.0", "pkg"], AS_OF, []),
        ("/bin/sh", ["-c", "exec x"], None, []),
    ], ids=["no-date", "npx-unpinned", "uvx-unpinned", "uvx-range", "bad-date", "both", "not-fetched"])
    def test_the_rule_fails_a_server_without_them(self, command, args, as_of, lacking, launch, g):
        assert self.lacks({"command": command, "args": args}, as_of, launch, g) == lacking


# --- the parse ------------------------------------------------------------------


class TestTheArgumentsAreTheComposersShape:
    @pytest.mark.parametrize("argv", [
        [],
        ["--needs", "A", "--", "x"],          # no server name
        ["s", "--nope", "A", "--", "x"],      # an option the composer never writes
        ["s", "--needs", "A"],                # no `--`
        ["s", "--"],                          # no command
        ["s", "--needs", "A", "--required", "B", "--", "x"],  # required outside needs
    ])
    def test_anything_else_is_refused(self, launch, argv):
        with pytest.raises(launch.UsageError):
            launch.parse(argv)

    def test_options_are_optional(self, launch):
        assert launch.parse(["s", "--", "cmd", "a b", "--x"]) == launch.Entry(
            "s", (), (), "", "cmd", ("a b", "--x"), "", "")

    def test_the_date_is_read_back(self, launch):
        entry = launch.parse(["s", "--as-of", AS_OF, "--", "npx", "-y", SPEC])
        assert (entry.binary, entry.as_of, entry.command) == ("", AS_OF, "npx")

    @pytest.mark.parametrize("bad", ["2026-02-30", "2026-5-9", "20260509", "2026-05-09T00:00", "soon"])
    def test_a_date_that_is_not_one_is_refused(self, launch, bad):
        with pytest.raises(launch.UsageError):
            launch.parse(["s", "--as-of", bad, "--", "npx"])

    @pytest.mark.parametrize("value", [AS_OF, "2024-02-29", "2026-02-30", "2026-5-9", "20260509",
                                       "2026-05-09T00:00", "", 20260509, None])
    def test_the_composer_and_the_launcher_agree_on_a_date(self, launch, value, fleet_dir):
        from claudlobby.mcp_direct import fragment_as_of

        paths = make_paths(fleet_dir)
        (fleet_dir / "library" / "mcp" / "demo.json").write_text(json.dumps({"_resolve_as_of": value}))
        assert bool(fragment_as_of(connectors.find_server(paths, "demo"), paths)) == launch.is_date(value)

    def test_the_cutoff_is_the_end_of_the_day_in_utc(self, launch):
        # npm reads a bare date as the START of the day; uv as its end, locally.
        assert launch.cutoff(AS_OF) == CUTOFF
        assert launch.dated("npx", AS_OF) == [f"--before={CUTOFF}"]
        assert launch.dated("uvx", AS_OF) == ["--exclude-newer", CUTOFF]
        assert launch.dated("npx", "") == [] and launch.dated("python3", AS_OF) == []


# --- how a server starts ----------------------------------------------------------


class TestHowAnNpxServerStarts:
    ARGS = ["-y", SPEC, "--flag"]

    def test_the_installed_copy_runs_under_node(self, tmp_path: Path, launch, g):
        entry = _write_package(_package_dir(tmp_path))
        how = launch.resolve("npx", self.ARGS, tmp_path, g)
        assert (how.argv, how.how, how.spec) == (["node", str(entry), "--flag"], "pinned", SPEC)

    def test_the_copy_beats_a_global_binary(self, tmp_path: Path, launch, g):
        entry = _write_package(_package_dir(tmp_path))
        how = launch.resolve("npx", self.ARGS, tmp_path, g, "demo-mcp",
                             which=lambda _n: "/usr/local/bin/demo-mcp")
        assert how.argv == ["node", str(entry), "--flag"] and how.how == "pinned"

    def test_without_a_copy_the_global_binary_runs(self, tmp_path: Path, launch, g):
        how = launch.resolve("npx", self.ARGS, tmp_path, g, "demo-mcp",
                             which=lambda _n: "/usr/local/bin/demo-mcp")
        assert (how.argv, how.how, how.reason) == (
            ["node", "/usr/local/bin/demo-mcp", "--flag"], "global", launch.NOT_INSTALLED)

    def test_without_either_it_keeps_npx_and_says_not_installed(self, tmp_path: Path, launch, g):
        how = launch.resolve("npx", self.ARGS, tmp_path, g, "demo-mcp", which=lambda _n: None)
        assert (how.argv, how.how, how.reason) == (["npx", *self.ARGS], "npx", launch.NOT_INSTALLED)

    def test_a_range_is_never_run_from_a_copy(self, tmp_path: Path, launch, g):
        how = launch.resolve("npx", ["-y", "@scope/demo-mcp@^1.2.0"], tmp_path, g)
        assert how.how == "npx" and how.reason == "not an exact version pin"

    def test_args_that_name_no_package_keep_npx_with_no_binary(self, tmp_path: Path, launch, g):
        how = launch.resolve("npx", ["--package", "x@1", "y"], tmp_path, g, "y",
                             which=lambda _n: "/usr/local/bin/y")
        assert (how.argv, how.how, how.reason) == (
            ["npx", "--package", "x@1", "y"], "npx", "names no package")

    def test_an_unknown_data_root_says_so(self, launch, g):
        how = launch.resolve("npx", self.ARGS, None, g)
        assert how.how == "npx" and "CLAUDLOBBY_ROOT is not set" in how.reason

    def test_any_other_command_starts_as_composed(self, tmp_path: Path, launch, g):
        how = launch.resolve("uvx", ["--from", "x==1", "x"], tmp_path, g, "node",
                             which=lambda _n: "/usr/bin/node")
        assert (how.argv, how.how) == (["uvx", "--from", "x==1", "x"], "as-composed")


class TestWhichScriptACopyRuns:
    """npx's own rule (libnpmexec `getBinFromManifest`), and only plain node scripts."""

    def _entry(self, tmp_path: Path, launch, **kw):
        pkg = _package_dir(tmp_path)
        _write_package(pkg, **kw)
        return launch.entry_point(pkg, BARE)

    def test_a_dot_slash_entry_is_normalised(self, tmp_path: Path, launch):
        path, why = self._entry(tmp_path, launch, bin_field={"demo-mcp": "./dist/index.js"})
        assert why == "" and path == _package_dir(tmp_path) / "dist" / "index.js"

    def test_a_string_bin_is_the_package_entry(self, tmp_path: Path, launch):
        path, why = self._entry(tmp_path, launch, bin_field="dist/index.js")
        assert why == "" and path.name == "index.js"

    def test_with_several_bins_the_one_named_after_the_package_wins(self, tmp_path: Path, launch):
        pkg = _package_dir(tmp_path)
        _write_package(pkg, bin_field={"other": "dist/other.js", "demo-mcp": "dist/index.js"})
        (pkg / "dist" / "other.js").write_text("#!/usr/bin/env node\n")
        path, why = launch.entry_point(pkg, BARE)
        assert why == "" and path.name == "index.js"

    def test_several_bins_none_named_after_the_package_is_refused(self, tmp_path: Path, launch):
        pkg = _package_dir(tmp_path)
        _write_package(pkg, bin_field={"a": "dist/index.js", "b": "dist/b.js"})
        (pkg / "dist" / "b.js").write_text("#!/usr/bin/env node\n")
        path, why = launch.entry_point(pkg, BARE)
        assert path is None and why.startswith("cannot tell which bin npx would run")

    def test_a_bin_outside_the_package_is_refused(self, tmp_path: Path, launch):
        path, why = self._entry(tmp_path, launch, bin_field={"demo-mcp": "../../evil.js"})
        assert path is None and why == "bin entry points outside the package"

    def test_a_flagged_shebang_is_refused(self, tmp_path: Path, launch):
        path, why = self._entry(tmp_path, launch, first_line="#!/usr/bin/env -S node --max-old-space-size=64")
        assert path is None and why.startswith("entry point is not a plain node script")

    def test_a_shell_script_is_refused(self, tmp_path: Path, launch):
        path, why = self._entry(tmp_path, launch, first_line="#!/bin/sh")
        assert path is None and why.startswith("entry point is not a plain node script")

    def test_a_missing_entry_is_refused(self, tmp_path: Path, launch):
        pkg = _package_dir(tmp_path)
        _write_package(pkg)
        (pkg / "dist" / "index.js").unlink()
        assert launch.entry_point(pkg, BARE) == (None, "entry point missing")

    def test_no_package_json_is_not_installed(self, tmp_path: Path, launch):
        assert launch.entry_point(_package_dir(tmp_path), BARE) == (None, launch.NOT_INSTALLED)

    def test_a_torn_package_json_is_unreadable(self, tmp_path: Path, launch):
        pkg = _package_dir(tmp_path)
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text("{")
        path, why = launch.entry_point(pkg, BARE)
        assert path is None and why.startswith("unreadable package.json")


class TestHowADatedServerStarts:
    """1e: a date picks the copy installed as of that day, and is given to npx
    or uvx when no copy runs."""

    NPX_ARGS = ["-y", SPEC, "--flag"]
    UVX_ARGS = UVX["args"]

    def test_the_launcher_dates_the_grammars_package_commands(self, launch, g):
        # The launcher names them itself so a start without its grammar
        # still knows a dated server (the next test).
        assert set(launch.COPY_ROOTS) == set(g.WARM_RUNTIMES)

    def test_without_the_grammar_a_dated_server_still_runs_as_of_its_date(self, tmp_path: Path, launch):
        how = launch.resolve("npx", self.NPX_ARGS, tmp_path, None, as_of=AS_OF)
        assert (how.argv, how.how) == (["npx", f"--before={CUTOFF}", *self.NPX_ARGS], "npx")
        assert "cannot be loaded" in how.reason

    def test_the_npm_copy_for_its_date_runs(self, tmp_path: Path, launch, g):
        entry = _write_package(_package_dir(tmp_path, as_of=AS_OF))
        how = launch.resolve("npx", self.NPX_ARGS, tmp_path, g, as_of=AS_OF)
        assert (how.argv, how.how) == (["node", str(entry), "--flag"], "pinned")
        assert str(tmp_path / "state" / "mcp" / "npm" / AS_OF) in str(entry)

    def test_a_copy_for_another_date_is_not_its_copy(self, tmp_path: Path, launch, g):
        _write_package(_package_dir(tmp_path))                       # 1d's, undated
        _write_package(_package_dir(tmp_path, as_of="2026-01-01"))   # another day's
        how = launch.resolve("npx", self.NPX_ARGS, tmp_path, g, as_of=AS_OF)
        assert how.how == "npx" and how.reason == launch.NOT_INSTALLED

    def test_without_its_copy_npx_runs_as_of_the_date_never_the_global_binary(self, tmp_path: Path, launch, g):
        how = launch.resolve("npx", self.NPX_ARGS, tmp_path, g, "demo-mcp",
                             which=lambda _n: "/usr/local/bin/demo-mcp", as_of=AS_OF)
        assert how.argv == ["npx", f"--before={CUTOFF}", *self.NPX_ARGS]
        assert (how.how, how.reason) == ("npx", launch.NOT_INSTALLED)

    def test_the_uv_copy_runs_its_command_on_its_own_python(self, tmp_path: Path, launch, g):
        copy = _uv_copy_dir(tmp_path)
        script = _write_uv_copy(copy)
        how = launch.resolve("uvx", self.UVX_ARGS, tmp_path, g, as_of=AS_OF)
        assert how.argv == [str(copy / "bin" / "python"), str(script), "--flag"]
        assert (how.how, how.spec) == ("pinned", UV_SPEC)
        assert copy == tmp_path / "state" / "mcp" / "uv" / AS_OF / "demo-uv@1.0.0"

    def test_without_its_copy_uvx_runs_as_of_the_date(self, tmp_path: Path, launch, g):
        how = launch.resolve("uvx", self.UVX_ARGS, tmp_path, g, as_of=AS_OF)
        assert how.argv == ["uvx", "--exclude-newer", CUTOFF, *self.UVX_ARGS]
        assert (how.how, how.reason) == ("uvx", launch.NOT_INSTALLED)

    def test_a_copy_whose_python_is_gone_runs_uvx(self, tmp_path: Path, launch, g):
        _write_uv_copy(_uv_copy_dir(tmp_path), python=tmp_path / "removed" / "python3.12")
        how = launch.resolve("uvx", self.UVX_ARGS, tmp_path, g, as_of=AS_OF)
        assert (how.how, how.reason) == ("uvx", launch.PYTHON_GONE)
        assert launch.PYTHON_GONE in launch.WARM_FIXES

    def test_a_copy_without_the_command_runs_uvx_and_warm_cannot_fix_it(self, tmp_path: Path, launch, g):
        _write_uv_copy(_uv_copy_dir(tmp_path), entry=None)
        how = launch.resolve("uvx", self.UVX_ARGS, tmp_path, g, as_of=AS_OF)
        assert how.how == "uvx" and how.reason == "the copy has no 'demo-uv' command"
        assert how.reason not in launch.WARM_FIXES

    @pytest.mark.parametrize("args, reason", [
        (["--from", "demo-uv>=1", "demo-uv"], "not an exact version pin"),
        (["--from", "demo-uv[extra]==1.0.0", "demo-uv"], "not an exact version pin"),
        (["demo-uv"], "not an exact version pin"),
        (["--python", "3.12", "--from", UV_SPEC, "demo-uv"], "names no package"),
    ], ids=["range", "extras", "bare-unpinned", "uv-options-first"])
    def test_what_no_copy_can_run_says_why(self, tmp_path: Path, launch, g, args, reason):
        how = launch.resolve("uvx", args, tmp_path, g, as_of=AS_OF)
        assert (how.argv, how.how, how.reason) == (
            ["uvx", "--exclude-newer", CUTOFF, *args], "uvx", reason)

    def test_the_bare_shape_runs_the_command_named_after_the_package(self, tmp_path: Path, launch, g):
        script = _write_uv_copy(_uv_copy_dir(tmp_path))
        how = launch.resolve("uvx", [UV_SPEC, "--tools", "x"], tmp_path, g, as_of=AS_OF)
        assert how.how == "pinned" and how.argv[1:] == [str(script), "--tools", "x"]

    def test_a_uvx_server_with_no_date_starts_as_composed(self, tmp_path: Path, launch, g):
        _write_uv_copy(_uv_copy_dir(tmp_path))
        how = launch.resolve("uvx", self.UVX_ARGS, tmp_path, g)
        assert (how.argv, how.how) == (["uvx", *self.UVX_ARGS], "as-composed")

    def test_which_servers_have_a_copy(self, launch, g):
        assert launch.copy_pin(g, "npx", self.NPX_ARGS) == (SPEC, BARE, VERSION)
        assert launch.copy_pin(g, "npx", self.NPX_ARGS, AS_OF) == (SPEC, BARE, VERSION)
        assert launch.copy_pin(g, "uvx", self.UVX_ARGS, AS_OF) == (UV_SPEC, UV_BARE, UV_VERSION)
        assert launch.copy_pin(g, "uvx", self.UVX_ARGS) is None, "no date, no uv copy"
        assert launch.copy_pin(g, "python3", ["x.py"], AS_OF) is None


# --- the launcher as a bot runs it -----------------------------------------------


_SERVER = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["SERVER_OUT"], "w") as fh:
    keys = os.environ.get("SERVER_ENV_KEYS", "KEEP,TOKEN,HA_URL").split(",")
    json.dump({"argv": sys.argv[1:], "pid": os.getpid(),
               "env": {k: os.environ.get(k) for k in keys}}, fh)
sys.exit(int(os.environ.get("SERVER_RC", "0")))
"""


class _Bot:
    """A launcher run the way Claude Code starts one, with stand-in servers."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.root = tmp_path / "data"
        self.root.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.out = tmp_path / "server.json"
        self.events = tmp_path / "events.jsonl"
        self.server = tmp_path / "server.py"
        self.server.write_text(_SERVER)
        self.server.chmod(0o755)
        for name in ("node", "npx", "uvx"):
            stub = self.bin / name
            stub.write_text(f"#!/bin/sh\nexec {sys.executable} {self.server} {name} \"$@\"\n")
            stub.chmod(0o755)

    def env(self, **extra) -> dict:
        env = constructed_env(CLAUDLOBBY_ROOT=self.root, SERVER_OUT=self.out,
                              CONNECTOR_LAUNCH_EVENTS_FILE=self.events, KEEP="kept")
        env["PATH"] = f"{self.bin}:{env.get('PATH', '')}"
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def run(self, args: list[str], **extra):
        proc = subprocess.Popen([sys.executable, str(LAUNCHER), *args], env=self.env(**extra),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = proc.communicate(timeout=60)
        return proc, out, err

    def started(self) -> dict | None:
        return json.loads(self.out.read_text()) if self.out.exists() else None

    def recorded(self) -> list[dict]:
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text().splitlines()]


class TestTheLauncherAtStart:
    def test_an_empty_required_key_starts_nothing_and_says_why(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(
            ["slack", "--needs", "TOKEN", "--required", "TOKEN", "--", str(bot.server)],
            TOKEN="", FLEET_NAME="demo")
        assert proc.returncode == 1
        assert bot.started() is None, "the server ran with its required key empty"
        assert "slack not started: TOKEN is empty" in err
        assert "claudlobby --fleet demo config validate" in err
        [event] = bot.recorded()
        assert event["type"] == "connector_not_started"
        assert event["data"]["server"] == "slack" and event["data"]["empty"] == ["TOKEN"]

    @pytest.mark.parametrize("value", [None, "${TOKEN}", "x-${TOKEN}"],
                             ids=["not-set", "unfilled", "unfilled-inside"])
    def test_a_required_key_with_no_value_starts_nothing(self, tmp_path: Path, value):
        """Claude Code leaves `${TOKEN}` as written when the session has no
        TOKEN, so an entry passing a key under its own name hands the server
        those characters. Seen on a canary, 2026-12-15: Notion started with
        its key the literal placeholder."""
        bot = _Bot(tmp_path)
        extra = {} if value is None else {"TOKEN": value}
        proc, _out, err = bot.run(
            ["notion", "--needs", "TOKEN", "--required", "TOKEN", "--", str(bot.server)], **extra)
        assert proc.returncode == 1
        assert bot.started() is None, "the server ran with no key"
        assert "notion not started: TOKEN is empty" in err
        [event] = bot.recorded()
        assert event["type"] == "connector_not_started" and event["data"]["empty"] == ["TOKEN"]

    def test_an_unfilled_key_it_only_needs_is_recorded_and_the_server_starts(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(["mine", "--needs", "TOKEN", "--", str(bot.server)],
                                  TOKEN="${TOKEN}")
        assert proc.returncode == 0 and bot.started() is not None
        assert "TOKEN empty; starting anyway" in err
        [event] = bot.recorded()
        assert event["type"] == "connector_key_empty" and event["data"]["empty"] == ["TOKEN"]

    @pytest.mark.parametrize("value", ["t0ken", "a$b{c}", "${OTHER}x", "$TOKEN"])
    def test_a_key_with_a_value_is_not_empty(self, launch, value):
        """Only a reference to the key's own name is Claude Code's unfilled
        placeholder; a dollar sign in a real key is the key."""
        assert launch.is_empty("TOKEN", {"TOKEN": value}) is False

    def test_an_empty_key_it_only_needs_is_recorded_and_the_server_starts(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(["mine", "--needs", "TOKEN", "--", str(bot.server)], TOKEN="")
        assert proc.returncode == 0 and bot.started() is not None
        assert "starting anyway" in err
        [event] = bot.recorded()
        assert event["type"] == "connector_key_empty" and event["data"]["empty"] == ["TOKEN"]

    def test_a_set_key_starts_the_server_in_its_place(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(
            ["mine", "--needs", "TOKEN", "--required", "TOKEN", "--", str(bot.server),
             "a b", "--x"], TOKEN="t0ken", SERVER_RC=7)
        started = bot.started()
        assert proc.returncode == 7, "the exit status is the server's own"
        assert started["pid"] == proc.pid, "exec: the launcher added no process"
        assert started["argv"] == ["a b", "--x"], "args reach the server unchanged"
        assert started["env"] == {"KEEP": "kept", "TOKEN": "t0ken", "HA_URL": None}
        assert bot.recorded() == [] and err == ""

    def test_an_npx_server_without_a_copy_keeps_npx_and_names_the_fix(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(["demo", "--", "npx", "-y", SPEC, "--flag"])
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["npx", "-y", SPEC, "--flag"]
        [event] = bot.recorded()
        assert event["type"] == "connector_npx_fallback"
        assert event["data"]["package"] == SPEC and event["data"]["reason"] == "not installed"
        assert "host cache warm" in event["data"]["fix"] and "host cache warm" in err

    def test_an_npx_server_with_a_copy_runs_it_under_node(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        entry = _write_package(_package_dir(bot.root))
        proc, _out, _err = bot.run(["demo", "--", "npx", "-y", SPEC, "--flag"])
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["node", str(entry), "--flag"]
        assert bot.recorded() == []

    def test_arguments_of_another_shape_are_a_usage_error(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(["demo", "--bogus", "x", "--", "npx"])
        assert proc.returncode == 2 and "Usage:" in err and bot.started() is None


class TestTheLauncherStartsADatedCopy:
    """1e, as a bot runs it: the copy for the entry's date, in the launcher's
    own process, else npx or uvx as of that date, recorded with why."""

    UV_ARGV = ["uvdemo", "--as-of", AS_OF, "--", "uvx", *UVX["args"]]

    def test_a_uv_copy_runs_in_the_launchers_own_process(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        script = _write_uv_copy(_uv_copy_dir(bot.root))
        proc, _out, err = bot.run(self.UV_ARGV)
        started = bot.started()
        assert proc.returncode == 0
        assert started["pid"] == proc.pid, "no uv process, and no launcher, beside the server"
        assert started["script"] == str(script) and started["argv"] == ["--flag"]
        assert started["env"]["KEEP"] == "kept", "the environment is the bot's own"
        assert bot.recorded() == [] and err == ""

    def test_with_the_copy_missing_it_runs_uvx_as_of_the_date_and_says_why(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, err = bot.run(self.UV_ARGV)
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["uvx", "--exclude-newer", CUTOFF, *UVX["args"]]
        [event] = bot.recorded()
        assert event["type"] == "connector_uvx_fallback"
        assert event["data"]["package"] == UV_SPEC and event["data"]["as_of"] == AS_OF
        assert event["data"]["reason"] == "not installed"
        assert "host cache warm" in event["data"]["fix"] and "host cache warm" in err

    def test_with_its_python_gone_it_runs_uvx_and_says_why(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        _write_uv_copy(_uv_copy_dir(bot.root), python=tmp_path / "removed" / "python3.12")
        proc, _out, err = bot.run(self.UV_ARGV)
        assert proc.returncode == 0
        assert bot.started()["argv"][:3] == ["uvx", "--exclude-newer", CUTOFF]
        [event] = bot.recorded()
        assert event["type"] == "connector_uvx_fallback"
        assert event["data"]["reason"] == "its Python is gone"
        assert "its Python is gone" in err and "host cache warm" in err

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory whatever its mode")
    def test_a_copy_it_cannot_read_runs_uvx_and_says_why(self, tmp_path: Path):
        """No traceback, and not a reason warm fixes: warm would replace a copy
        it cannot read."""
        bot = _Bot(tmp_path)
        copy = _uv_copy_dir(bot.root)
        _write_uv_copy(copy)
        copy.chmod(0)
        try:
            proc, _out, err = bot.run(self.UV_ARGV)
        finally:
            copy.chmod(0o755)
        assert proc.returncode == 0, err
        assert bot.started()["argv"] == ["uvx", "--exclude-newer", CUTOFF, *UVX["args"]]
        [event] = bot.recorded()
        assert event["type"] == "connector_uvx_fallback"
        assert event["data"]["reason"] == "copy unreadable (PermissionError)"
        assert "host cache warm" not in event["data"]["fix"]

    def test_a_grammar_that_fails_as_it_loads_still_starts_the_server(self, tmp_path: Path):
        """A grammar that raises as it loads takes a missing grammar's path: the
        dated fall back, recorded, rather than a traceback and no server."""
        bot = _Bot(tmp_path)
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        launcher = scripts / LAUNCHER.name
        launcher.write_text(LAUNCHER.read_text())
        (scripts / "mcp-package-grammar.py").write_text('raise RuntimeError("broken on purpose")\n')
        proc = subprocess.run(
            [sys.executable, str(launcher), "demo", "--as-of", AS_OF, "--", "npx", "-y", SPEC, "--flag"],
            env=bot.env(), capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0 and "Traceback" not in proc.stderr, proc.stderr
        assert bot.started()["argv"] == ["npx", f"--before={CUTOFF}", "-y", SPEC, "--flag"]
        [event] = bot.recorded()
        assert event["type"] == "connector_npx_fallback"
        assert "mcp-package-grammar.py beside this file cannot be loaded" in event["data"]["reason"]

    def test_a_uvx_server_with_no_date_starts_as_composed(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        proc, _out, _err = bot.run(["uvdemo", "--", "uvx", *UVX["args"]])
        assert proc.returncode == 0 and bot.started()["argv"] == ["uvx", *UVX["args"]]
        assert bot.recorded() == []

    def test_a_dated_npm_copy_runs_under_node(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        entry = _write_package(_package_dir(bot.root, as_of=AS_OF))
        proc, _out, _err = bot.run(["demo", "--as-of", AS_OF, "--", "npx", "-y", SPEC, "--flag"])
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["node", str(entry), "--flag"]
        assert bot.recorded() == []

    def test_a_dated_npx_server_without_its_copy_runs_npx_as_of_the_date(self, tmp_path: Path):
        """Not the copy 1d installed with no date."""
        bot = _Bot(tmp_path)
        _write_package(_package_dir(bot.root))
        proc, _out, _err = bot.run(
            ["demo", "--as-of", AS_OF, "--", "npx", "-y", SPEC, "--flag"])
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["npx", f"--before={CUTOFF}", "-y", SPEC, "--flag"]
        [event] = bot.recorded()
        assert event["type"] == "connector_npx_fallback" and event["data"]["as_of"] == AS_OF


GH_SPEC = "@modelcontextprotocol/server-github@2025.4.8"
GH_BARE, GH_VERSION = GH_SPEC.rsplit("@", 1)
WRAPPER = REPO / "claudlobby" / "_runtime_scripts" / "github-app-mcp-wrapper.py"


class TestAServerStartsInsideItsWrapper:
    """1e: a fragment's `_wrapper` (the GitHub App's token refresher) is
    started in place of the server and handed the command the launcher
    resolved, so the server inside it runs from the same dated copy, or the
    same dated fall back, as without it."""

    def _wrapper(self, bot: _Bot) -> Path:
        stub = bot.bin / "stand-in-wrapper"
        stub.write_text(f"#!/bin/sh\nexec {sys.executable} {bot.server} wrapper \"$@\"\n")
        stub.chmod(0o755)
        return stub

    def test_the_wrapper_is_given_the_dated_copy(self, tmp_path: Path):
        bot = _Bot(tmp_path)
        entry = _write_package(_package_dir(bot.root, as_of=AS_OF))
        wrapper = self._wrapper(bot)
        proc, _out, _err = bot.run(
            ["demo", "--as-of", AS_OF, "--wrapper", str(wrapper), "--", "npx", "-y", SPEC])
        assert proc.returncode == 0
        started = bot.started()
        assert started["argv"] == ["wrapper", "node", str(entry)]
        assert started["pid"] == proc.pid, "the launcher adds no process beside the wrapper"
        assert bot.recorded() == []

    def test_without_its_copy_the_wrapper_is_given_npx_as_of_the_date_and_it_is_recorded(
        self, tmp_path: Path
    ):
        bot = _Bot(tmp_path)
        wrapper = self._wrapper(bot)
        proc, _out, err = bot.run(
            ["demo", "--as-of", AS_OF, "--wrapper", str(wrapper), "--", "npx", "-y", SPEC])
        assert proc.returncode == 0
        assert bot.started()["argv"] == ["wrapper", "npx", f"--before={CUTOFF}", "-y", SPEC]
        [event] = bot.recorded()
        assert event["type"] == "connector_npx_fallback"
        assert event["data"]["reason"] == "not installed" and event["data"]["as_of"] == AS_OF
        assert "host cache warm" in err

    def test_a_wrapper_that_is_not_an_absolute_path_is_refused(self, launch):
        with pytest.raises(launch.UsageError, match="absolute"):
            launch.parse(["demo", "--wrapper", "wrap.py", "--", "npx", "-y", SPEC])

    def test_the_github_app_server_runs_from_github_jsons_copy_as_the_app(self, tmp_path: Path):
        """The shipped chain: launcher, then the real token wrapper (one shot),
        then the server from the dated copy github.json also starts, with the
        App's token and without GITHUB_PAT."""
        bot = _Bot(tmp_path)
        as_of = _shipped_as_of("github-app")
        entry = write_npm_package(_package_dir(bot.root, GH_BARE, GH_VERSION, as_of),
                                  name=GH_BARE, version=GH_VERSION)
        mint = tmp_path / "mint"
        mint.write_text("#!/bin/sh\nprintf 'ghs_APPTOKEN'\n")
        mint.chmod(0o755)
        proc, _out, err = bot.run(
            ["github-app", "--as-of", as_of, "--wrapper", str(WRAPPER), "--", "npx", "-y", GH_SPEC],
            GITHUB_APP_MINT_CLI=mint, GITHUB_MCP_ONE_SHOT="1", GITHUB_PAT="ghp_DECOYOWNERTOKEN",
            SERVER_ENV_KEYS="GITHUB_PERSONAL_ACCESS_TOKEN,GITHUB_PAT")
        assert proc.returncode == 0, err
        started = bot.started()
        assert started["argv"] == ["node", str(entry)]
        assert started["pid"] == proc.pid
        assert started["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghs_APPTOKEN"
        assert started["env"]["GITHUB_PAT"] is None, "GITHUB_PAT reached the server"
        assert bot.recorded() == []

    def test_the_shipped_github_app_entry_carries_its_date_and_its_wrapper(self, fleet_dir: Path, launch):
        equip_bot_with_mcp(fleet_dir, {"github-app": None})
        server = _compose(fleet_dir)["github-app"]
        entry = launch.parse(server["args"])
        assert entry.as_of == _shipped_as_of("github-app") == _shipped_as_of("github")
        assert entry.wrapper == str(
            make_paths(fleet_dir).package.runtime_native / "github-app-mcp-wrapper.py")
        assert (entry.command, entry.args) == ("npx", ("-y", GH_SPEC))
        assert entry.needs == (), "the App's values may live in the host file"

    @pytest.mark.parametrize("value", ["../x.py", "a/b.py", "", "..", 3])
    def test_a_wrapper_that_is_not_a_script_name_stops_the_composition(self, fleet_dir: Path, value):
        (fleet_dir / "library" / "mcp" / "wrapped.json").write_text(
            json.dumps({"wrapped": NPX, "_wrapper": value}))
        equip_bot_with_mcp(fleet_dir, {"wrapped": None})
        with pytest.raises(ValueError, match="_wrapper"):
            _compose(fleet_dir)

    def test_a_wrapper_that_names_no_runtime_script_stops_the_composition(self, fleet_dir: Path):
        # A typo would compose a path the launcher cannot exec at every start.
        frag = fleet_dir / "library" / "mcp" / "wrapped.json"
        frag.write_text(json.dumps({"wrapped": NPX, "_wrapper": "github-app-mcp-wraper.py"}))
        equip_bot_with_mcp(fleet_dir, {"wrapped": None})
        with pytest.raises(ValueError, match="github-app-mcp-wraper.py") as raised:
            _compose(fleet_dir)
        assert "wrapped.json" in str(raised.value) and "is missing" in str(raised.value)


class TestNoKeyReachesTheReportingProcess:
    def test_the_event_shell_gets_neither_the_key_nor_a_copy_of_it(self, tmp_path: Path):
        """The report runs in a shell this file starts. It is given the bot's
        environment minus every variable the server reads, and minus any other
        variable holding one of their values (an entry's env can copy a key)."""
        bot = _Bot(tmp_path)
        seen = tmp_path / "bash-seen"
        stub = bot.bin / "bash"
        stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {seen}.argv\nenv > {seen}.env\n")
        stub.chmod(0o755)
        env_over = {"TOKEN": "s3cret-value", "ALIAS": "s3cret-value", "HA_URL": ""}
        proc = subprocess.run(
            [sys.executable, str(LAUNCHER), "mine", "--needs", "HA_URL,TOKEN", "--",
             str(bot.server)],
            env={k: v for k, v in bot.env(**env_over).items()
                 if k not in ("CONNECTOR_LAUNCH_EVENTS_FILE", "PLANE_EMIT_DISABLED")},
            capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0 and bot.started() is not None
        argv = Path(f"{seen}.argv").read_text()
        assert "connector_key_empty" in argv, "positive control: the report ran"
        dumped = Path(f"{seen}.env").read_text()
        assert "s3cret-value" not in dumped and "s3cret-value" not in argv
        names = {line.split("=", 1)[0] for line in dumped.splitlines()}
        assert not names & {"TOKEN", "ALIAS", "HA_URL"}, names
        assert "KEEP" in names, "the rest of the environment is passed"


# --- what the cache check asks for --------------------------------------------------


class TestCacheCheck:
    """`--cache-check` says what the bots start from that a warm may have to
    download: a `copy` row per missing copy, and a row per package that starts
    through the npx or uvx cache."""

    def _ask(self, root: Path, *files):
        return subprocess.run([sys.executable, str(LAUNCHER), "--cache-check", *map(str, files)],
                              env=constructed_env(CLAUDLOBBY_ROOT=root),
                              capture_output=True, text=True, timeout=60)

    def _rows(self, root: Path, servers: dict) -> list[str]:
        r = self._ask(root, write_bot_mcp(root, servers))
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()

    def test_a_missing_copy_is_the_only_row_of_its_server(self, tmp_path: Path):
        assert self._rows(tmp_path, {"demo": launched("demo", "npx", "-y", SPEC)}) == [f"copy\t{SPEC}"]

    def test_a_server_whose_copy_is_there_has_no_row(self, tmp_path: Path):
        _write_package(_package_dir(tmp_path))
        _write_uv_copy(_uv_copy_dir(tmp_path))
        assert self._rows(tmp_path, {
            "demo": launched("demo", "npx", "-y", SPEC),
            "uvdemo": launched("uvdemo", "uvx", *UVX["args"], as_of=AS_OF),
        }) == []

    def test_a_copy_that_cannot_run_starts_through_the_cache(self, tmp_path: Path):
        # install keeps it, so asking for the copy again would never change the answer.
        _write_package(_package_dir(tmp_path), first_line="#!/bin/sh")
        assert self._rows(tmp_path, {"demo": launched("demo", "npx", "-y", SPEC)}) == [
            f"npx\t{SPEC}\t{BARE}"]

    def test_a_server_with_no_copy_pin_starts_through_the_cache(self, tmp_path: Path):
        assert self._rows(tmp_path, {
            "ranged": launched("ranged", "npx", "-y", f"{BARE}@^1.2.0", as_of=AS_OF),
            "undated": launched("undated", "uvx", "--from", "Demo_Uv==1.0", "demo"),
        }) == [f"npx\t{BARE}@^1.2.0\t{BARE}", "uvx\tDemo_Uv==1.0\tdemo-uv"]

    def test_what_starts_through_neither_has_no_row(self, tmp_path: Path):
        torn = tmp_path / "torn.json"
        torn.write_text("{")
        f = write_bot_mcp(tmp_path, {
            "script": launched("script", "/bin/sh", "-c", "exec server"),
            "unnamed": launched("unnamed", "uvx", "--python", "3.12", "x"),
            "unwrapped": {"command": "npx", "args": ["-y", "other-mcp@1.0.0"]},
            "remote": {"type": "http", "url": "https://example.invalid/mcp"},
        })
        r = self._ask(tmp_path, f, torn, tmp_path / "absent" / ".mcp.json")
        assert (r.returncode, r.stdout) == (0, "")

    def test_a_dated_pin_is_named_with_its_date(self, tmp_path: Path):
        _write_package(_package_dir(tmp_path))  # 1d's undated copy is not this one
        assert self._rows(tmp_path, {
            "demo": launched("demo", "npx", "-y", SPEC, as_of=AS_OF),
            "uvdemo": launched("uvdemo", "uvx", *UVX["args"], as_of=AS_OF),
        }) == [f"copy\t{SPEC} as of {AS_OF}", f"copy\t{UV_SPEC} as of {AS_OF}"]

    def test_a_uv_copy_whose_python_is_gone_is_missing(self, tmp_path: Path):
        _write_uv_copy(_uv_copy_dir(tmp_path), python=tmp_path / "removed-python")
        assert self._rows(tmp_path, {
            "uvdemo": launched("uvdemo", "uvx", *UVX["args"], as_of=AS_OF),
        }) == [f"copy\t{UV_SPEC} as of {AS_OF}"]

    def test_a_package_two_bots_start_has_one_row(self, tmp_path: Path):
        servers = {"demo": launched("demo", "npx", "-y", SPEC),
                   "undated": launched("undated", "uvx", "x-mcp")}
        r = self._ask(tmp_path, write_bot_mcp(tmp_path, servers), write_bot_mcp(tmp_path, servers, "other"))
        assert r.stdout.splitlines() == [f"copy\t{SPEC}", "uvx\tx-mcp\tx-mcp"]

    def test_without_an_absolute_data_root_it_cannot_answer(self, tmp_path: Path):
        f = write_bot_mcp(tmp_path, {"demo": launched("demo", "npx", "-y", SPEC)})
        r = self._ask(Path("relative"), f)
        assert (r.returncode, r.stdout) == (2, "") and "CLAUDLOBBY_ROOT" in r.stderr


class TestTheCacheProbeCountsWhatBotsStart:
    """`check-npx-cache.sh` over the launcher's answer. The daily reload warms
    when it fails, so it must fail for what a warm downloads, and for nothing
    else, or it could never pass."""

    PIN = "demo-mcp@1.2.3"

    def _run(self, tmp_path: Path, root: Path):
        for d in ("_npx", "global", "uvcache"):
            (tmp_path / d).mkdir(exist_ok=True)
        env = constructed_env(CLAUDLOBBY_ROOT=root, NPX_CACHE_DIR=tmp_path / "_npx",
                              NPM_GLOBAL_ROOT=tmp_path / "global", UV_CACHE_DIR=tmp_path / "uvcache")
        return subprocess.run(["bash", str(CHECKER)], capture_output=True, text=True, env=env)

    def _bot_starts_it(self, root: Path, **kw) -> None:
        write_bot_mcp(root, {"demo": launched("demo", "npx", "-y", self.PIN, **kw)})

    def test_with_nothing_composed_nothing_is_missing(self, tmp_path: Path):
        r = self._run(tmp_path, tmp_path / "clroot")
        assert r.returncode == 0, r.stdout + r.stderr

    def test_a_missing_copy_fails_it_with_the_fix(self, tmp_path: Path):
        root = tmp_path / "clroot"
        self._bot_starts_it(root)
        r = self._run(tmp_path, root)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "1 pinned copy MISSING" in r.stdout and self.PIN in r.stdout
        assert "packages MISSING" not in r.stdout, "its package is not wanted in the npx cache"
        assert "Fix: claudlobby host cache warm" in r.stdout

    def test_a_copy_passes_it_with_nothing_in_the_npx_or_uvx_cache(self, tmp_path: Path):
        """A warm leaves those caches empty for a server that has a copy, so
        counting them would report its package missing for good."""
        root = tmp_path / "clroot"
        write_bot_mcp(root, {
            "demo": launched("demo", "npx", "-y", self.PIN),
            "uvdemo": launched("uvdemo", "uvx", *UVX["args"], as_of=AS_OF)})
        _write_package(_package_dir(root, "demo-mcp"), name="demo-mcp")
        _write_uv_copy(_uv_copy_dir(root))
        r = self._run(tmp_path, root)
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout == "check-npx-cache: no pinned copy missing ✓\n"

    def test_a_copy_that_cannot_run_is_looked_up_in_the_npx_cache(self, tmp_path: Path):
        root = tmp_path / "clroot"
        self._bot_starts_it(root)
        _write_package(_package_dir(root, "demo-mcp"), name="demo-mcp", first_line="#!/bin/sh")
        r = self._run(tmp_path, root)
        assert r.returncode == 1 and f"npx:{self.PIN}" in r.stdout, r.stdout + r.stderr
        assert "pinned copy" not in r.stdout
        _write_package(tmp_path / "_npx" / "abc123" / "node_modules" / "demo-mcp", name="demo-mcp")
        assert self._run(tmp_path, root).returncode == 0

    def test_a_leftover_bot_directory_does_not_fail_it(self, tmp_path: Path):
        # Warm downloads only for declared bots, so a directory the fleet no
        # longer declares would otherwise fail the probe, and warm, every day.
        root = tmp_path / "clroot"
        self._bot_starts_it(root)
        (root / "fleet.yaml").write_text("fleet:\n  bots:\n    other:\n      expertise: [x]\n")
        r = self._run(tmp_path, root)
        assert r.returncode == 0, r.stdout + r.stderr
        (root / "fleet.yaml").write_text("fleet:\n  bots:\n    lead:\n      expertise: [x]\n")
        assert self._run(tmp_path, root).returncode == 1, "a declared bot still counts"

    def test_a_uv_copy_whose_python_is_gone_fails_it(self, tmp_path: Path):
        root = tmp_path / "clroot"
        write_bot_mcp(root, {"uvdemo": launched("uvdemo", "uvx", *UVX["args"], as_of=AS_OF)})
        _write_uv_copy(_uv_copy_dir(root), python=tmp_path / "removed-python")
        r = self._run(tmp_path, root)
        assert r.returncode == 1 and f"{UV_SPEC} as of {AS_OF}" in r.stdout, r.stdout + r.stderr


# --- warm-cache installs the copies -----------------------------------------------


class _FakeNpm(SubprocessRecorder):
    """`npm install --prefix <dir> ... <spec>` lays the package out as npm would;
    `fail=True` leaves a partial tree and exits 1; `first_line` sets the entry's."""

    def __init__(self, *, fail: bool = False, first_line: str = "#!/usr/bin/env node"):
        super().__init__()
        self.fail = fail
        self.first_line = first_line

    def __call__(self, argv, *a, **kw):
        result = super().__call__(argv, *a, **kw)
        if argv[:2] == ["npm", "install"]:
            prefix = Path(argv[argv.index("--prefix") + 1])
            bare, version = argv[-1].rsplit("@", 1)
            pkg = prefix / "node_modules" / bare
            if self.fail:
                pkg.mkdir(parents=True, exist_ok=True)
                (pkg / "package.json").write_text("{")  # torn mid-write
                return subprocess.CompletedProcess(argv, 1, "", "npm ERR! network ETIMEDOUT")
            write_npm_package(pkg, name=bare, version=version, first_line=self.first_line)
        return result


class TestWarmCacheInstallsTheCopies:
    def _run(self, fleet_dir: Path, monkeypatch, npm: _FakeNpm, *, dry_run=False, summary=None) -> int:
        monkeypatch.setattr(subprocess, "run", npm)
        return cmd_warm_cache(warm_cache_args(fleet_dir, dry_run=dry_run), summary=summary)

    def _installs(self, npm: _FakeNpm) -> list[list[str]]:
        return [c for c in npm.argv_for("npm") if c[1:2] == ["install"]]

    def test_every_bots_pin_lands_in_state_mcp(self, fleet_dir: Path, monkeypatch, launch, g):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        [call] = self._installs(npm)
        assert call[-1] == SPEC
        assert {"--no-audit", "--no-fund"} <= set(call)
        assert "--prefer-offline" not in call, (
            "npm would trust its cached version list and miss a pin published since")
        prefix = Path(call[call.index("--prefix") + 1])
        final = fleet_dir / "state" / "mcp" / "npm" / SPEC
        assert prefix != final and prefix.parent == final.parent, (
            "npm must install into a sibling of the final dir, never the final dir")
        assert (_package_dir(fleet_dir) / "package.json").is_file()
        assert not prefix.exists(), "the temporary install dir was left behind"
        assert npm.calls == [call], "a server with a copy gets its copy and nothing else"
        # ...and the launcher now starts it from that copy.
        assert launch.resolve("npx", NPX["args"], fleet_dir, g).how == "pinned"

    def test_a_present_copy_is_not_reinstalled(self, fleet_dir: Path, monkeypatch):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        _write_package(_package_dir(fleet_dir))
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert npm.calls == []

    def test_a_copy_that_cannot_run_is_kept_and_its_package_goes_to_the_npx_cache(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        npm = _FakeNpm(first_line="#!/bin/sh")
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert "cannot run from a pinned copy" in caplog.text and SPEC in caplog.text
        assert npm.argv_for("npx") == [["npx", "--yes", "--package", SPEC, "-c", "true"]]
        assert (_package_dir(fleet_dir) / "package.json").is_file(), "the reason lasts"
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert self._installs(npm) == [], "an install that ends the same way is not repeated"
        assert npm.argv_for("npx"), "it still starts through npx"

    def test_an_emptied_copy_is_replaced(self, fleet_dir: Path, monkeypatch):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        _write_package(_package_dir(fleet_dir))
        (_package_dir(fleet_dir) / "package.json").unlink()
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert len(self._installs(npm)) == 1
        assert (_package_dir(fleet_dir) / "package.json").is_file()

    def test_a_failed_install_leaves_no_copy_and_fails_the_warm(self, fleet_dir: Path, monkeypatch, caplog):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        summary = {}
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch, _FakeNpm(fail=True), summary=summary) == 1
        assert SPEC in summary["failed"]
        assert not (fleet_dir / "state" / "mcp" / "npm" / SPEC).exists()
        leftovers = list((fleet_dir / "state" / "mcp" / "npm" / "@scope").iterdir())
        assert leftovers == [], f"a torn install was left on disk: {leftovers}"
        assert SPEC in caplog.text and "ETIMEDOUT" in caplog.text

    def test_a_dry_run_names_the_install_and_runs_nothing(self, fleet_dir: Path, monkeypatch, caplog):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        npm = _FakeNpm()
        with caplog.at_level(logging.INFO):
            assert self._run(fleet_dir, monkeypatch, npm, dry_run=True) == 0
        assert self._installs(npm) == []
        assert "would install" in caplog.text and SPEC in caplog.text

    def test_without_the_launcher_it_downloads_nothing_and_fails(self, fleet_dir: Path, monkeypatch, caplog):
        from claudlobby import mcp_direct

        def broken(_paths):
            raise mcp_direct.LauncherUnavailable("cannot load connector-launch.py")

        monkeypatch.setattr(mcp_direct, "launcher", broken)
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        npm = _FakeNpm()
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch, npm) == 1
        assert npm.calls == []
        assert "cannot load connector-launch.py" in caplog.text

    def test_no_installer_is_given_a_time_limit_or_can_wait_for_input(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch
    ):
        """npm and uv have their own network timeouts, and a slow host's
        download that is still arriving is not a failed one. With no limit, a
        question nobody can answer would hold the warm for good."""
        equip_bot_with_mcp(fleet_dir, {"demo": NPX, "undated": UVX, "uvdemo": UVX})
        (fleet_dir / "library" / "mcp" / "uvdemo.json").write_text(
            json.dumps({"uvdemo": UVX, "_resolve_as_of": AS_OF}))
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert {argv[0] for argv in fake.calls} == {"npm", "uv", "uvx"}
        assert [kw["timeout"] for kw in fake.kwargs if "timeout" in kw] == []
        assert {kw["stdin"] for kw in fake.kwargs} == {subprocess.DEVNULL}


class _FakeUv(_FakeNpm):
    """`npm` as `_FakeNpm`, and `uv` as uv lays a copy out: `uv venv ... <dir>`
    makes the environment, its `bin/python` linked to ``python`` (outside it,
    as uv links one of its managed Pythons); `uv pip install --python <py> ...`
    adds the command's script. `fail=True` makes `uv pip install` exit 1."""

    def __init__(self, python: Path, *, fail: bool = False):
        super().__init__()
        self.python = python
        self.uv_fail = fail

    def __call__(self, argv, *a, **kw):
        result = super().__call__(argv, *a, **kw)
        if argv[:2] == ["uv", "venv"]:
            if not self.python.exists():
                self.python.parent.mkdir(parents=True, exist_ok=True)
                self.python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
                self.python.chmod(0o755)
            _write_uv_copy(Path(argv[-1]), entry=None, python=self.python)
        if argv[:3] == ["uv", "pip", "install"]:
            if self.uv_fail:
                return subprocess.CompletedProcess(
                    argv, 1, "", "error: No solution found when resolving dependencies")
            venv = Path(argv[argv.index("--python") + 1]).parent.parent
            _write_uv_copy(venv, python=self.python)
        return result


class TestWarmInstallsEachCopyAsOfItsDate:
    """1e: with the fragment's date, warm passes npm and npx `--before` and uv
    and uvx `--exclude-newer`, and installs a copy per date."""

    def _run(self, fleet_dir: Path, monkeypatch, fake: _FakeUv, *, dry_run=False, summary=None) -> int:
        monkeypatch.setattr(subprocess, "run", fake)
        return cmd_warm_cache(warm_cache_args(fleet_dir, dry_run=dry_run), summary=summary)

    @staticmethod
    def _uv(fake: _FakeUv, verb: str) -> list[list[str]]:
        return [c for c in fake.argv_for("uv") if c[1] == verb]

    def test_an_npm_copy_installs_before_the_end_of_its_date(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch, launch, g
    ):
        _equip_dated(fleet_dir, {"demo": NPX})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        [call] = [c for c in fake.argv_for("npm") if c[1:2] == ["install"]]
        assert call[-1] == SPEC and f"--before={CUTOFF}" in call
        prefix = Path(call[call.index("--prefix") + 1])
        assert prefix.parent == launch.copy_dir(fleet_dir, "npx", BARE, VERSION, AS_OF).parent
        assert (_package_dir(fleet_dir, as_of=AS_OF) / "package.json").is_file()
        assert not _package_dir(fleet_dir).exists(), "the undated copy is another copy"
        assert fake.calls == [call], "a server with a copy gets its copy and nothing else"
        assert launch.resolve("npx", NPX["args"], fleet_dir, g, as_of=AS_OF).how == "pinned"

    def test_a_uv_copy_is_built_as_of_its_date_and_renamed_into_place(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch, launch, g
    ):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        final = _uv_copy_dir(fleet_dir)
        [venv] = self._uv(fake, "venv")
        built = Path(venv[-1])
        assert venv == ["uv", "venv", "--managed-python", "--relocatable", str(built)]
        assert built.parent.parent == final.parent and built.parent != final, (
            "uv must build in a sibling of the final dir, never the final dir")
        [pip] = self._uv(fake, "pip")
        assert pip == ["uv", "pip", "install", "--python", str(built / "bin" / "python"),
                       "--exclude-newer", CUTOFF, UV_SPEC]
        assert fake.calls == [venv, pip], "a server with a copy gets its copy and nothing else"
        assert {str(kw["cwd"]) for kw in fake.kwargs} == {str(final.parent)}, (
            "uv runs from the copies' directory, so no project where warm runs changes it")
        assert launch.uv_copy_state(final) == "" and (final / "bin" / UV_BARE).is_file()
        assert not built.parent.exists(), "the temporary build dir was left behind"
        started = launch.resolve("uvx", UVX["args"], fleet_dir, g, as_of=AS_OF)
        assert (started.how, started.argv[:2]) == (
            "pinned", [str(final / "bin" / "python"), str(final / "bin" / UV_BARE)])

    def test_a_copy_for_another_date_is_left_and_this_dates_is_installed_beside_it(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch
    ):
        """A copy is per date: a running server may have the other date's open,
        so it is not rewritten, and nothing starts from it for this date."""
        old_npm = _package_dir(fleet_dir, as_of="2026-01-01")
        _write_package(old_npm)
        old_uv = _uv_copy_dir(fleet_dir, as_of="2026-01-01")
        _write_uv_copy(old_uv)
        _equip_dated(fleet_dir, {"demo": NPX, "uvdemo": UVX})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert [c for c in fake.argv_for("npm") if c[1:2] == ["install"]], "npm installed"
        assert self._uv(fake, "venv") and self._uv(fake, "pip"), "uv installed"
        assert (_package_dir(fleet_dir, as_of=AS_OF) / "package.json").is_file()
        assert (_uv_copy_dir(fleet_dir) / "bin" / UV_BARE).is_file()
        assert (old_npm / "package.json").is_file() and (old_uv / "bin" / UV_BARE).is_file()

    def test_a_uv_copy_whose_python_is_gone_is_replaced(self, fleet_dir: Path, tmp_path: Path, monkeypatch, launch):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        _write_uv_copy(_uv_copy_dir(fleet_dir), python=tmp_path / "removed-python")
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert len(self._uv(fake, "venv")) == 1
        assert launch.uv_copy_state(_uv_copy_dir(fleet_dir)) == ""

    def test_a_present_uv_copy_is_not_reinstalled(self, fleet_dir: Path, tmp_path: Path, monkeypatch):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        _write_uv_copy(_uv_copy_dir(fleet_dir))
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert fake.argv_for("uv") == []

    def test_a_failed_uv_install_leaves_no_copy_and_fails_the_warm(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch, caplog
    ):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        summary = {}
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch,
                             _FakeUv(tmp_path / "managed" / "python3", fail=True),
                             summary=summary) == 1
        assert summary["failed"] == [f"{UV_SPEC} as of {AS_OF}"]
        final = _uv_copy_dir(fleet_dir)
        assert not final.exists() and list(final.parent.iterdir()) == [], (
            "a torn install was left on disk")
        assert "No solution found" in caplog.text

    def test_a_dated_server_with_no_copy_pin_is_downloaded_as_of_its_date(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch
    ):
        ranged = f"{BARE}@^1.2.0"
        _equip_dated(fleet_dir, {"demo": {**NPX, "args": ["-y", ranged]},
                                 "uvdemo": {**UVX, "args": ["--from", "demo-uv>=1", UV_BARE]}})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert fake.calls == [
            ["npx", f"--before={CUTOFF}", "--yes", "--package", ranged, "-c", "true"],
            ["uvx", "--exclude-newer", CUTOFF, "--from", "demo-uv>=1", "python", "-I", "-c", ""]]

    def test_a_fleet_that_uses_only_github_app_gets_github_jsons_copy(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch, launch, g
    ):
        """The App's server is the GitHub server's own pin and date, started
        inside its token wrapper, so warm installs that one copy for it."""
        equip_bot_with_mcp(fleet_dir, {"github-app": None})
        as_of = _shipped_as_of("github-app")
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        [call] = [c for c in fake.argv_for("npm") if c[1:2] == ["install"]]
        assert call[-1] == GH_SPEC and f"--before={launch.cutoff(as_of)}" in call
        copy = _package_dir(fleet_dir, GH_BARE, GH_VERSION, as_of)
        assert (copy / "package.json").is_file()
        assert copy == _package_dir(fleet_dir, GH_BARE, GH_VERSION, _shipped_as_of("github")), (
            "one copy serves github and github-app")
        assert launch.resolve("npx", ["-y", GH_SPEC], fleet_dir, g, as_of=as_of).how == "pinned"

    def test_an_undated_uvx_server_gets_no_copy(self, fleet_dir: Path, tmp_path: Path, monkeypatch):
        equip_bot_with_mcp(fleet_dir, {"uvdemo": UVX})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        assert self._run(fleet_dir, monkeypatch, fake) == 0
        assert fake.calls == [["uvx", "--from", UV_SPEC, "python", "-I", "-c", ""]]

    def test_a_dry_run_names_each_dated_install_and_runs_nothing(
        self, fleet_dir: Path, tmp_path: Path, monkeypatch, caplog
    ):
        _equip_dated(fleet_dir, {"demo": NPX, "uvdemo": UVX})
        fake = _FakeUv(tmp_path / "managed" / "python3")
        with caplog.at_level(logging.INFO):
            assert self._run(fleet_dir, monkeypatch, fake, dry_run=True) == 0
        assert fake.calls == []
        assert f"{SPEC} as of {AS_OF}: would install" in caplog.text
        assert f"{UV_SPEC} as of {AS_OF}: would install" in caplog.text


# --- validate says what an empty key does -------------------------------------------


class TestValidateSaysWhatAnEmptyKeyDoes:
    """The launcher refuses a shipped server whose secret key is empty, so
    validate must not tell the operator that server starts anonymously."""

    def _lines(self, fleet_dir: Path, origin: str) -> list[str]:
        from claudlobby.validator import validate

        report = validate(load_test_fleet(fleet_dir), make_paths(fleet_dir))
        return [m for _kind, m in report.categorized() if origin in m]

    def test_a_shipped_servers_empty_secret_key_says_it_will_not_start(
        self, fleet_dir: Path, monkeypatch
    ):
        monkeypatch.delenv("SLACK_TOKEN", raising=False)
        equip_bot_with_mcp(fleet_dir, {"slack": None})
        lines = self._lines(fleet_dir, "mcp/slack requires SLACK_TOKEN")
        assert lines and all("connector launcher will not start" in m for m in lines), lines
        assert not any("ANONYMOUSLY" in m for m in lines), lines

    def test_a_fleets_own_server_still_says_it_starts(self, fleet_dir: Path, monkeypatch):
        monkeypatch.delenv("TOKEN", raising=False)
        (fleet_dir / "library" / "mcp" / "mine.json").write_text(json.dumps({
            "mine": {"command": "python3", "args": ["x.py"], "env": {"TOKEN": "${TOKEN}"}},
            "_env_contract": {"TOKEN": {"secret": True}},
        }))
        equip_bot_with_mcp(fleet_dir, {"mine": None})
        lines = self._lines(fleet_dir, "mcp/mine requires TOKEN")
        assert lines and all("ANONYMOUSLY" in m for m in lines), lines


class TestValidateWarnsOfTheOldGithubAppShape:
    """A fleet's own github-app.json from before 1e starts the token wrapper
    itself, and the wrapper now exits at every start without the command the
    launcher hands it. `config validate` warns, never fails, so the operator
    sees it before the update reaches a bot."""

    OLD = {"github-app": {"command": "/bin/sh",
                          "args": ["-c", 'exec "${CLAUDLOBBY_NATIVE_DIR}/github-app-mcp-wrapper.py"']}}

    @staticmethod
    def _found(fleet_dir: Path) -> tuple[list[str], list[str]]:
        from claudlobby.validator import validate

        report = validate(load_test_fleet(fleet_dir), make_paths(fleet_dir))
        warned = [m for kind, m in report.categorized()
                  if kind == "github-app" and "github-app-mcp-wrapper.py" in m]
        return warned, [e for e in report.errors if "github-app-mcp-wrapper.py" in e]

    def test_a_fleets_own_fragment_in_the_old_shape_warns(self, fleet_dir: Path):
        (fleet_dir / "library" / "mcp" / "github-app.json").write_text(json.dumps(self.OLD))
        equip_bot_with_mcp(fleet_dir, {"github-app": None})
        warned, errors = self._found(fleet_dir)
        assert len(warned) == 1 and '"_wrapper": "github-app-mcp-wrapper.py"' in warned[0], warned
        assert "library/connectors/README.md" in warned[0] and errors == []

    def test_the_shipped_fragment_does_not(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"github-app": None})
        assert self._found(fleet_dir) == ([], [])


# --- doctor reads what the bots launch ----------------------------------------------


class TestDoctorNamesWhatWouldStartThroughNpx:
    def _checks(self, fleet_dir: Path) -> list:
        from claudlobby.doctor import DoctorReport, check_mcp_launch

        report = DoctorReport()
        check_mcp_launch(load_test_fleet(fleet_dir), make_paths(fleet_dir), report)
        return [c for c in report.checks if c.name == "mcp-launch"]

    def test_a_missing_copy_warns_with_the_fix(self, fleet_dir: Path):
        _equip_dated(fleet_dir, {"demo": NPX})
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn"
        assert "lead/demo" in check.detail and "not installed" in check.detail
        assert "host cache warm" in check.detail

    def test_a_range_warns_without_a_fix_warm_cannot_give(self, fleet_dir: Path):
        ranged = {**NPX, "args": ["-y", "@scope/demo-mcp@^1.2.0"]}
        _equip_dated(fleet_dir, {"demo": ranged})
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn" and "not an exact version pin" in check.detail
        assert "host cache warm" not in check.detail

    # --- 1e ---

    def test_a_missing_uv_copy_warns_with_the_fix(self, fleet_dir: Path):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn"
        assert "lead/uvdemo (uvx demo-uv==1.0.0: not installed)" in check.detail
        assert "host cache warm" in check.detail

    def test_a_missing_copy_says_what_its_last_install_came_to(self, fleet_dir: Path, monkeypatch):
        """The update's own reason for that copy, or for its whole stage; a daily job
        that is at it now says so instead, while that job runs. Another program
        with that job's pid is not it."""
        from claudlobby import git_update
        from claudlobby.commands.host_env_cache import daily_download
        from claudlobby.doctor import DoctorReport, check_mcp_launch
        from claudlobby.paths import Paths
        from tests.package_fixtures import git_package

        _equip_dated(fleet_dir, {"demo": NPX})
        paths = Paths(fleet_dir, package=git_package(fleet_dir))
        _write_composed(fleet_dir)
        label, rows = f"{SPEC} as of {AS_OF}", {}
        monkeypatch.setattr(git_update, "read_update", lambda _installation: {"connectors": rows})

        def said() -> str:
            report = DoctorReport()
            check_mcp_launch(load_test_fleet(fleet_dir), paths, report)
            [check] = [c for c in report.checks if c.name == "mcp-launch"]
            return check.detail

        assert "the last update" not in said()
        rows.update({label: "npm install exited 1:\nnpm error code E404", "other@1.0.0": "not this one"})
        assert f"; {label}: the last update: npm install exited 1: npm error code E404 — run" in said()
        assert "not this one" not in said()
        rows.clear()
        rows["step"] = "application stage connectors refused (exit 2)"
        assert f"; {label}: the last update: application stage connectors refused (exit 2) — run" in said()
        record = daily_download(fleet_dir, load_test_fleet(fleet_dir).name)
        record.parent.mkdir(parents=True)
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "_connector-copies-tick", "x"])
        try:
            for pid in (job.pid, os.getpid(), 999999):
                record.write_text(f"pid={pid}\nstarted=2026-12-22T03:45:00Z\nstep={label}\n")
                assert (f"{label}: the daily job has been installing it since 2026-12-22T03:45:00Z (pid {pid})"
                        in said()) == (pid == job.pid)
        finally:
            job.kill()
            job.wait()

    def test_a_uv_copy_whose_python_is_gone_warns_with_the_fix(self, fleet_dir: Path, tmp_path: Path):
        _equip_dated(fleet_dir, {"uvdemo": UVX})
        _write_uv_copy(_uv_copy_dir(fleet_dir), python=tmp_path / "removed-python")
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn" and "its Python is gone" in check.detail
        assert "host cache warm" in check.detail

    def test_a_uv_copy_counts_as_an_npm_one_does(self, fleet_dir: Path):
        _equip_dated(fleet_dir, {"uvdemo": UVX, "demo": NPX})
        _write_uv_copy(_uv_copy_dir(fleet_dir))
        _write_package(_package_dir(fleet_dir, as_of=AS_OF))
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "pass" and "2 local server(s)" in check.detail

    def test_a_server_with_no_date_is_named(self, fleet_dir: Path):
        """A fleet's own fragment with no date composes as before 1e, and
        doctor names it, npx and uvx alike."""
        equip_bot_with_mcp(fleet_dir, {"demo": NPX, "uvdemo": UVX})
        _write_package(_package_dir(fleet_dir))
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn" and "have no date" in check.detail
        assert "lead/demo" in check.detail and "lead/uvdemo" in check.detail
        assert "_resolve_as_of" in check.detail

    def test_all_servers_from_copies_passes(self, fleet_dir: Path):
        # Dated (1e): an undated npx or uvx server is named, so no pass.
        _equip_dated(fleet_dir, {"demo": NPX})
        _write_package(_package_dir(fleet_dir, as_of=AS_OF))
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "pass" and "1 local server(s)" in check.detail

    def test_a_file_composed_before_the_launcher_is_named(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        target = make_paths(fleet_dir).bot_runtime("lead") / ".mcp.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"mcpServers": {"demo": NPX}}))
        [check] = self._checks(fleet_dir)
        assert check.status == "warn"
        assert "composed before the connector launcher" in check.detail and "lead/demo" in check.detail

    def test_a_bot_never_generated_adds_no_line(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        assert self._checks(fleet_dir) == []

    def test_it_is_part_of_the_doctor_run(self):
        import inspect

        from claudlobby import doctor

        assert "check_mcp_launch(fleet, paths, report)" in inspect.getsource(doctor.run_doctor)


# --- the record ----------------------------------------------------------------------


def test_the_events_are_registered_with_their_severity():
    from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY

    assert SYSTEM_EVENT_SEVERITY["connector_not_started"] == "critical"
    assert SYSTEM_EVENT_SEVERITY["connector_key_empty"] == "notice"
    assert SYSTEM_EVENT_SEVERITY["connector_npx_fallback"] == "notice"
    assert SYSTEM_EVENT_SEVERITY["connector_uvx_fallback"] == "notice"


def test_the_launcher_is_executable_and_python39_stdlib():
    assert os.access(LAUNCHER, os.X_OK)
    source = LAUNCHER.read_text()
    assert source.startswith("#!/usr/bin/env python3\n")
    import ast

    tree = ast.parse(source)
    imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module}
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported
