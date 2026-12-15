"""#3399, 1d: every local MCP server starts through one launcher.

`claudlobby/_runtime_scripts/connector-launch.py` is the command of every
composed `.mcp.json` entry that runs on the computer. The entry's arguments name
the server, the variables it reads (names only), the ones it cannot work
without, and its fragment's global binary. At each start the launcher:

* starts nothing when a REQUIRED key is empty (not set, set empty, or the
  `${NAME}` Claude Code leaves when it cannot fill one), says why on stderr
  and records `connector_not_started` (critical);
* starts the server when a key it only NEEDS is empty, and records
  `connector_key_empty`;
* runs an npx server's exact pin from the copy `host cache warm` installs under
  `state/mcp/npm/`, else the fragment's global binary, else npx, and records a
  fall back to npx with its reason;
* replaces itself with the server: same process, same environment, the
  server's own exit status.

`host cache warm`, `host doctor` and the cache probe ask this same file, so none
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

from claudlobby.commands.core import cmd_warm_cache
from tests.conftest import (
    SubprocessRecorder,
    connector_launcher,
    constructed_env,
    equip_bot_with_mcp,
    equip_grammar,
    load_test_fleet,
    make_paths,
    warm_cache_args,
    write_npm_package,
)

REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "claudlobby" / "_runtime_scripts" / "connector-launch.py"
CHECKER = REPO / "claudlobby" / "_runtime_scripts" / "check-npx-cache.sh"

SPEC = "@scope/demo-mcp@1.2.3"
BARE = "@scope/demo-mcp"
VERSION = "1.2.3"
NPX = {"command": "npx", "args": ["-y", SPEC, "--flag"], "env": {"TOKEN": "${TOKEN}"}}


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


def _package_dir(root: Path, bare: str = BARE, version: str = VERSION) -> Path:
    return connector_launcher().package_dir(root, bare, version)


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


# --- what the composer writes ------------------------------------------------


class TestTheComposerWrapsEveryLocalServer:
    def test_a_shipped_fragment_requires_its_secret_key(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["slack"]))
        server = _compose(fleet_dir)["slack"]
        assert server["command"] == str(
            make_paths(fleet_dir).package.runtime_native / "connector-launch.py"
        )
        assert server["args"] == [
            "slack", "--needs", "SLACK_TOKEN", "--required", "SLACK_TOKEN", "--",
            "npx", "-y", "slack-mcp-server@1.2.3", "--transport", "stdio",
        ]
        assert server["env"]["SLACK_MCP_XOXP_TOKEN"] == "${SLACK_TOKEN}", "env is unchanged"

    def test_only_the_secret_keys_of_a_shipped_fragment_are_required(self, fleet_dir: Path):
        # Home Assistant reads a URL (not secret) and a token (secret).
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(["homeassistant"]))
        args = _compose(fleet_dir)["homeassistant"]["args"]
        assert args[:6] == [
            "homeassistant", "--needs", "HA_TOKEN,HA_URL", "--required", "HA_TOKEN", "--",
        ]
        assert args[6:] == ["uvx", "--from", "hass-mcp==0.6.0", "hass-mcp"]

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
            "uvx", ("--from", "hass-mcp==0.6.0", "hass-mcp"),
        )

    def test_no_server_starts_any_other_way(self, fleet_dir: Path):
        # Every shipped fragment with a command, composed: each goes through the launcher.
        shipped = sorted(p.stem for p in (REPO / "library" / "mcp").glob("*.json"))
        local = []
        for name in shipped:
            frag = json.loads((REPO / "library" / "mcp" / f"{name}.json").read_text())
            if any(isinstance(v, dict) and v.get("command") for k, v in frag.items()
                   if not k.startswith("_")):
                local.append(name)
        assert len(local) >= 10, local  # a negative that asserts nothing is no evidence
        equip_bot_with_mcp(fleet_dir, dict.fromkeys(local))
        composed = _compose(fleet_dir)
        assert sorted(composed) == local
        for name, server in composed.items():
            assert Path(server["command"]).name == "connector-launch.py", name
            assert server["args"][0] == name and "--" in server["args"], name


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
            "s", (), (), "", "cmd", ("a b", "--x"))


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


# --- the launcher as a bot runs it -----------------------------------------------


_SERVER = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["SERVER_OUT"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "pid": os.getpid(),
               "env": {k: os.environ.get(k) for k in ("KEEP", "TOKEN", "HA_URL")}}, fh)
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
        for name in ("node", "npx"):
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


# --- the copies the probe asks for -------------------------------------------------


class TestMissingCopies:
    def _composed(self, tmp_path: Path, servers: dict) -> Path:
        path = tmp_path / "bots" / "lead" / ".mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": servers}))
        return path

    def _ask(self, root: Path, *files, **env):
        e = constructed_env(CLAUDLOBBY_ROOT=root, **env)
        return subprocess.run([sys.executable, str(LAUNCHER), "--missing-copies", *map(str, files)],
                              env=e, capture_output=True, text=True, timeout=60)

    def _wrapped(self, name: str, *command) -> dict:
        return {"command": "/install/claudlobby/_runtime_scripts/connector-launch.py",
                "args": [name, "--", *command]}

    def test_a_pin_a_bot_starts_with_no_copy_is_named(self, tmp_path: Path):
        f = self._composed(tmp_path, {"demo": self._wrapped("demo", "npx", "-y", SPEC)})
        r = self._ask(tmp_path, f)
        assert (r.returncode, r.stdout) == (0, SPEC + "\n")

    def test_a_present_copy_is_not(self, tmp_path: Path):
        _write_package(_package_dir(tmp_path))
        f = self._composed(tmp_path, {"demo": self._wrapped("demo", "npx", "-y", SPEC)})
        assert self._ask(tmp_path, f).stdout == ""

    def test_a_copy_that_installed_but_cannot_run_is_not(self, tmp_path: Path):
        # install keeps it, so asking again would never change the answer.
        _write_package(_package_dir(tmp_path), first_line="#!/bin/sh")
        f = self._composed(tmp_path, {"demo": self._wrapped("demo", "npx", "-y", SPEC)})
        assert self._ask(tmp_path, f).stdout == ""

    def test_ranges_other_commands_unwrapped_entries_and_bad_files_are_not(self, tmp_path: Path):
        f = self._composed(tmp_path, {
            "ranged": self._wrapped("ranged", "npx", "-y", "@scope/demo-mcp@^1.2.0"),
            "uv": self._wrapped("uv", "uvx", "--from", "x==1", "x"),
            "raw": {"command": "npx", "args": ["-y", "other-mcp@1.0.0"]},
            "remote": {"type": "http", "url": "https://example.invalid/mcp"},
        })
        torn = tmp_path / "torn.json"
        torn.write_text("{")
        r = self._ask(tmp_path, f, torn, tmp_path / "absent" / ".mcp.json")
        assert (r.returncode, r.stdout) == (0, "")

    def test_without_an_absolute_data_root_it_cannot_answer(self, tmp_path: Path):
        f = self._composed(tmp_path, {"demo": self._wrapped("demo", "npx", "-y", SPEC)})
        e = constructed_env()
        e.pop("CLAUDLOBBY_ROOT", None)
        r = subprocess.run([sys.executable, str(LAUNCHER), "--missing-copies", str(f)],
                           env=e, capture_output=True, text=True, timeout=60)
        assert r.returncode == 2 and "CLAUDLOBBY_ROOT" in r.stderr


class TestTheCacheProbeCountsAMissingCopy:
    """The daily reload warms when this probe fails, so a missing copy must fail
    it, and a pin no bot starts must not, or the probe could never pass."""

    def _root(self, tmp_path: Path) -> Path:
        root = tmp_path / "clroot"
        (root / "library" / "mcp").mkdir(parents=True)
        (root / "library" / "mcp" / "demo.json").write_text(
            json.dumps({"demo": {"command": "npx", "args": ["-y", "demo-mcp@1.2.3"]}}))
        # Cached for npx, so only the copy can fail the probe.
        pkg = tmp_path / "_npx" / "abc123" / "node_modules" / "demo-mcp"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text('{"name":"demo-mcp"}')
        (tmp_path / "global").mkdir()
        return root

    def _run(self, tmp_path: Path, root: Path):
        env = constructed_env(CLAUDLOBBY_ROOT=root, CLAUDLOBBY_LIBRARY_DIR=root / "library",
                              NPX_CACHE_DIR=tmp_path / "_npx", NPM_GLOBAL_ROOT=tmp_path / "global")
        return subprocess.run(["bash", str(CHECKER)], capture_output=True, text=True, env=env)

    def _bot_starts_it(self, root: Path) -> None:
        f = root / "runtime" / "bots" / "lead" / ".mcp.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"mcpServers": {"demo": {
            "command": str(LAUNCHER), "args": ["demo", "--", "npx", "-y", "demo-mcp@1.2.3"]}}}))

    def test_a_pin_no_bot_starts_does_not_fail_it(self, tmp_path: Path):
        root = self._root(tmp_path)
        r = self._run(tmp_path, root)
        assert r.returncode == 0, r.stdout + r.stderr

    def test_a_bot_started_pin_with_no_copy_fails_it_with_the_fix(self, tmp_path: Path):
        root = self._root(tmp_path)
        self._bot_starts_it(root)
        r = self._run(tmp_path, root)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "1 pinned copy MISSING" in r.stdout and "demo-mcp@1.2.3" in r.stdout
        assert "packages MISSING" not in r.stdout, "the npx cache itself is warm"
        assert "Fix: claudlobby host cache warm" in r.stdout

    def test_the_copy_passes_it(self, tmp_path: Path):
        root = self._root(tmp_path)
        self._bot_starts_it(root)
        _write_package(_package_dir(root, "demo-mcp"), name="demo-mcp")
        r = self._run(tmp_path, root)
        assert r.returncode == 0, r.stdout + r.stderr

    def test_a_leftover_bot_directory_does_not_fail_it(self, tmp_path: Path):
        # Warm installs only for declared bots, so a directory the fleet no
        # longer declares would otherwise fail the probe, and warm, every day.
        root = self._root(tmp_path)
        (root / "fleet.yaml").write_text("fleet:\n  bots:\n    other:\n      expertise: [x]\n")
        self._bot_starts_it(root)
        r = self._run(tmp_path, root)
        assert r.returncode == 0, r.stdout + r.stderr
        (root / "fleet.yaml").write_text("fleet:\n  bots:\n    lead:\n      expertise: [x]\n")
        assert self._run(tmp_path, root).returncode == 1, "a declared bot still counts"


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
            pkg = prefix / "node_modules" / BARE
            if self.fail:
                pkg.mkdir(parents=True, exist_ok=True)
                (pkg / "package.json").write_text("{")  # torn mid-write
                return subprocess.CompletedProcess(argv, 1, "", "npm ERR! network ETIMEDOUT")
            _write_package(pkg, first_line=self.first_line)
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
        assert {"--prefer-offline", "--no-audit", "--no-fund"} <= set(call)
        prefix = Path(call[call.index("--prefix") + 1])
        final = fleet_dir / "state" / "mcp" / "npm" / SPEC
        assert prefix != final and prefix.parent == final.parent, (
            "npm must install into a sibling of the final dir, never the final dir")
        assert (_package_dir(fleet_dir) / "package.json").is_file()
        assert not prefix.exists(), "the temporary install dir was left behind"
        assert npm.argv_for("npx"), "the npx cache still warmed first"
        # ...and the launcher now starts it from that copy.
        assert launch.resolve("npx", NPX["args"], fleet_dir, g).how == "pinned"

    def test_a_present_copy_is_not_reinstalled(self, fleet_dir: Path, monkeypatch):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        _write_package(_package_dir(fleet_dir))
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert self._installs(npm) == []

    def test_a_copy_that_cannot_run_is_kept_and_not_asked_for_again(self, fleet_dir: Path, monkeypatch, caplog):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch, _FakeNpm(first_line="#!/bin/sh")) == 0
        assert "cannot run from a pinned copy" in caplog.text and SPEC in caplog.text
        assert (_package_dir(fleet_dir) / "package.json").is_file(), "the reason lasts"
        npm = _FakeNpm()
        assert self._run(fleet_dir, monkeypatch, npm) == 0
        assert self._installs(npm) == [], "an install that ends the same way is not repeated"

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

    def test_without_the_launcher_the_caches_still_warm_and_the_run_fails(
        self, fleet_dir: Path, monkeypatch, caplog
    ):
        from claudlobby import mcp_direct

        def broken(_paths):
            raise mcp_direct.LauncherUnavailable("cannot load connector-launch.py")

        monkeypatch.setattr(mcp_direct, "launcher", broken)
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        npm = _FakeNpm()
        with caplog.at_level(logging.WARNING):
            assert self._run(fleet_dir, monkeypatch, npm) == 1
        assert npm.argv_for("npx"), "the npx cache still warmed"
        assert self._installs(npm) == []
        assert "no pinned copy was installed" in caplog.text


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


# --- doctor reads what the bots launch ----------------------------------------------


class TestDoctorNamesWhatWouldStartThroughNpx:
    def _checks(self, fleet_dir: Path) -> list:
        from claudlobby.doctor import DoctorReport, check_mcp_launch

        report = DoctorReport()
        check_mcp_launch(load_test_fleet(fleet_dir), make_paths(fleet_dir), report)
        return [c for c in report.checks if c.name == "mcp-launch"]

    def test_a_missing_copy_warns_with_the_fix(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn"
        assert "lead/demo" in check.detail and "not installed" in check.detail
        assert "host cache warm" in check.detail

    def test_a_range_warns_without_a_fix_warm_cannot_give(self, fleet_dir: Path):
        ranged = {**NPX, "args": ["-y", "@scope/demo-mcp@^1.2.0"]}
        equip_bot_with_mcp(fleet_dir, {"demo": ranged})
        _write_composed(fleet_dir)
        [check] = self._checks(fleet_dir)
        assert check.status == "warn" and "not an exact version pin" in check.detail
        assert "host cache warm" not in check.detail

    def test_all_servers_from_copies_passes(self, fleet_dir: Path):
        equip_bot_with_mcp(fleet_dir, {"demo": NPX})
        _write_package(_package_dir(fleet_dir))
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
