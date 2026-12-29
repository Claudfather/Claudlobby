"""Native fresh/resume startup and retained explicit handoff/manager helpers.

Automatic context continuity uses an exact native session. Optional authored
handoff commands still share provider resolution and timestamp parsing.
"""

from __future__ import annotations

import subprocess
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.conftest import constructed_env, read_fleet_events
from tests.test_plane_events_door import _serving

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_COMMON = REPO_ROOT / "claudlobby/_runtime_scripts" / "lib-common.sh"
START_BOT = REPO_ROOT / "claudlobby/_runtime_scripts" / "start-bot.sh"


def _run(snippet: str, *args: str) -> tuple[str, int]:
    """Source lib-common.sh, run a snippet with positional args $2.., return (stdout, rc)."""
    proc = subprocess.run(
        ["bash", "-c", f'. "$1"; {snippet}', "_", str(LIB_COMMON), *args],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip(), proc.returncode


def _enabled(plugin: str = "someplugin", **marketplaces) -> str:
    """A bot's own settings, as the composer writes them: each plugin by its name and its marketplace."""
    return json.dumps({"enabledPlugins": {f"{plugin}@{name}": on for name, on in marketplaces.items()}})


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _session_md(tmp_path: Path, name: str, last_updated: str | None) -> Path:
    f = tmp_path / name
    if last_updated is None:
        f.write_text("## State\nbranch: x\n")  # legacy: no frontmatter
    else:
        f.write_text(
            f"---\ncwd: /x\nlast_updated: {last_updated}\nschema_version: 2\n---\n"
        )
    return f


def _startup_block(tmp_path: Path, bot: Path, account: Path, *, mode: str, command: str,
                   session_id: str = "00000000-0000-4000-8000-000000000000", cli=None):
    """Run start-bot.sh from the bridge-readiness wait up to the idle mark, what a
    session receives once its channel is up; return (payloads, log text, events), an event as its type and its fields.
    The CLI the resume gate asks is ``cli`` alone, never the caller's own."""
    sends, log, errors, events = (tmp_path / name for name in ("sends", "startup.log", "errors", "events"))
    source = START_BOT.read_text()
    start = source.index("esac\n", source.index('emit_fleet_event "rc_timeout"')) + len("esac\n")
    block = source[start:].split("# Mark bot as idle", 1)[0]
    script = r'''
. "$1"
set -Eeuo pipefail
trap 'printf "ERR\n" >> "$ERRORS"' ERR
pane_send_verified() { printf '%s\0' "$3" >> "$SENDS"; }
inject_stamp() { printf stamp; }
boot_send_settled() { :; }
emit_fleet_event() { printf '["%s", %s]\n' "$1" "$3" >> "$EVENTS"; }
''' + block
    env = {**os.environ, "BOT_DIR": str(bot), "TMUX_SOCKET": "private", "TMUX_SESSION": "worker",
           "LOG": str(log), "_PANE_READY_TICKS_BOOT": "1", "_native_mode": mode,
           "_native_session_id": session_id, "STARTUP_PROMPT": "Authored startup.",
           "SESSION_RESUME_COMMAND": command, "CLAUDE_CONFIG_DIR": str(account), "SENDS": str(sends),
           "ERRORS": str(errors), "EVENTS": str(events)}
    env.pop("RESUME_MAX_AGE_S", None)
    env.pop("CLAUDLOBBY_CLI", None)
    if cli is not None:
        env["CLAUDLOBBY_CLI"] = str(cli)
    result = subprocess.run(["/bin/bash", "-c", script, "_", str(LIB_COMMON)], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert not errors.exists(), result.stderr
    payloads = sends.read_bytes().decode().rstrip("\0").split("\0") if sends.exists() else []
    recorded = [tuple(json.loads(line)) for line in events.read_text().splitlines()] if events.exists() else []
    return payloads, (log.read_text() if log.exists() else ""), recorded


class TestNativeStartup:
    """Run the actual startup injection branch without a model or native service."""

    @pytest.mark.parametrize("mode", ["fresh", "resume"])
    @pytest.mark.parametrize("startup", ["", "Authored $literal, `text`, ! and\nsecond line."])
    def test_only_fresh_session_receives_authored_startup(self, tmp_path, mode, startup):
        sends, log, errors = (tmp_path / name for name in ("sends", "startup.log", "errors"))
        source = START_BOT.read_text()
        block = source[source.index('if [ "$_native_mode" = fresh ]; then'):].split("# Mark bot as idle", 1)[0]
        script = r'''
. "$1"
set -Eeuo pipefail
trap 'printf "ERR\n" >> "$ERRORS"' ERR
pane_send_verified() { printf '%s\0' "$3" >> "$SENDS"; }
inject_stamp() { printf stamp; }
boot_send_settled() { :; }
emit_fleet_event() { :; }
''' + block
        env = {**os.environ, "BOT_DIR": str(tmp_path), "TMUX_SOCKET": "private", "TMUX_SESSION": "worker",
               "LOG": str(log), "_PANE_READY_TICKS_BOOT": "1", "_native_mode": mode,
               "STARTUP_PROMPT": startup, "SESSION_RESUME_COMMAND": "/unavailable:session resume --auto",
               "SENDS": str(sends), "ERRORS": str(errors)}
        result = subprocess.run(["/bin/bash", "-c", script, "_", str(LIB_COMMON)], env=env,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert not errors.exists()
        payloads = sends.read_bytes().decode().rstrip("\0").split("\0") if sends.exists() else []
        assert payloads == (["set +H; " + startup] if mode == "fresh" and startup else [])
        if mode == "resume":
            assert "NATIVE RESUME" in log.read_text()

    @pytest.mark.parametrize("complete", [True, False])
    def test_boot_classifier_requires_authored_instructions_in_bootstrap(self, tmp_path, complete):
        prompt = 'Read "my brief" then act.'
        text = "set +H; FLEET_STARTUP_BOOTSTRAP_V1\nFLEET_STARTUP_INSTRUCTIONS_BEGIN\n"
        text += (prompt if complete else "different instructions") + "\nFLEET_STARTUP_INSTRUCTIONS_END"
        (tmp_path / "session.jsonl").write_text(json.dumps({
            "type": "user", "timestamp": "2026-10-01T00:01:00Z",
            "message": {"role": "user", "content": text}}, separators=(",", ":")) + "\n")
        output, rc = _run('if boot_start_class "$2" "$3" "$4"; then :; fi', str(tmp_path),
                          "2026-10-01T00:00:00Z", prompt)
        assert rc == 0
        assert output.split("\t")[0] == ("payload" if complete else "partial")


    @pytest.mark.parametrize("mode, handoff, command, sent, line, reason", [
        ("fresh", "recent", "/claudna:session resume --auto", True,
         "RESUME — injecting resume command [available; fresh session]", None),
        ("fresh", "legacy", "/claudna:session resume --auto", True, "RESUME — injecting", None),
        ("fresh", "garbled", "/claudna:session resume --auto", True, "RESUME — injecting", None),
        ("fresh", "stale", "/claudna:session resume --auto", False,
         "RESUME SKIP — fresh session; handoff older than 86400s", "too_old"),
        ("fresh", "absent", "/claudna:session resume --auto", False, None, None),
        ("fresh", "recent", "", False,
         "RESUME SKIP — fresh session and handoff, but no resume command [no-command]", "no-command"),
        ("fresh", "recent", "/absent:session resume --auto", False, "[provider-absent:absent]",
         "provider-absent:absent"),
        ("resume", "recent", "/claudna:session resume --auto", False, "NATIVE RESUME", None),
        ("resume", "stale", "/claudna:session resume --auto", False, "NATIVE RESUME", None),
    ])
    def test_a_fresh_session_resumes_from_its_saved_handoff_before_startup(
            self, tmp_path, mode, handoff, command, sent, line, reason):
        """#2696: the resume command precedes the authored startup only in a fresh session. #1638: a saved handoff
        that the new session isn't told to read is one event, with the reason; no handoff at all is none."""
        bot, account = tmp_path / "bot", tmp_path / "account"
        (bot / ".claude").mkdir(parents=True)
        (account / "plugins/cache/Claudfather/claudna").mkdir(parents=True)
        checkpoint = bot / ".claude/session.md"
        now = datetime.now(timezone.utc)
        if handoff == "recent":
            checkpoint.write_text(f"---\nlast_updated: {_iso(now)}\n---\ncontext\n")
        elif handoff == "stale":
            checkpoint.write_text(f"---\nlast_updated: {_iso(now - timedelta(days=2))}\n---\ncontext\n")
        elif handoff == "legacy":
            checkpoint.write_text("## State\nno frontmatter, so its mtime dates it\n")
        elif handoff == "garbled":
            checkpoint.write_text("---\nlast_updated: not a time\n---\nits mtime dates it\n")
        payloads, text, events = _startup_block(tmp_path, bot, account, mode=mode, command=command)
        startup = ["set +H; Authored startup."] if mode == "fresh" else []
        assert payloads == ([command] if sent else []) + startup
        assert (line in text) if line else "RESUME" not in text
        assert [(kind, fields["reason"], fields["handoff"]) for kind, fields in events] == (
            [("resume_skipped", reason, str(checkpoint))] if reason else [])

    @pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
    def test_a_fresh_start_types_no_command_of_a_plugin_that_the_bot_has_off(self, tmp_path, on):
        """The authored startup still goes in, and the record says why the handoff was not read."""
        bot, account = tmp_path / "bot", tmp_path / "account"
        (bot / ".claude").mkdir(parents=True)
        (account / "plugins/cache/Claudfather/claudna").mkdir(parents=True)
        (bot / ".claude/settings.local.json").write_text(_enabled("claudna", Claudfather=on))
        checkpoint = bot / ".claude/session.md"
        checkpoint.write_text(f"---\nlast_updated: {_iso(datetime.now(timezone.utc))}\n---\ncontext\n")
        command = "/claudna:session resume --auto"
        payloads, text, events = _startup_block(tmp_path, bot, account, mode="fresh", command=command)
        assert payloads == ([command] if on else []) + ["set +H; Authored startup."]
        assert ("[available; fresh session]" if on else "no resume command [plugin-off:claudna]") in text
        assert events == ([] if on else [
            ("resume_skipped", {"reason": "plugin-off:claudna", "handoff": str(checkpoint)})])

    @pytest.mark.parametrize("own, legacy, named, sent, line", [
        pytest.param("recent", "stale", True, True, "RESUME — injecting resume command [available; fresh session]",
                     id="own-recent-per-directory-stale"),
        pytest.param("stale", "recent", True, False, "RESUME SKIP — fresh session; handoff older than 86400s",
                     id="own-stale-per-directory-recent"),
        pytest.param(None, "recent", True, True, "RESUME — injecting", id="no-own-per-directory-recent"),
        pytest.param("recent", "stale", False, False, "RESUME SKIP — fresh session; handoff older than 86400s",
                     id="a-launch-the-record-does-not-name"),
    ])
    def test_a_fresh_session_resumes_from_the_handoff_its_replaced_session_saved(
            self, tmp_path, test_cli, own, legacy, named, sent, line):
        """#2924: a renewal records the session it replaced, and the gate judges the
        handoff that session saved: its own file (clauDNA 0.35) when it has one, else
        .claude/session.md. A launch the record does not name reads .claude/session.md.
        At main the gate read .claude/session.md alone."""
        from claudlobby import handoff_file, native_session
        bot, account = tmp_path / "bot", tmp_path / "account"
        (bot / ".claude").mkdir(parents=True)
        (bot / "data").mkdir()
        (account / "plugins/cache/Claudfather/claudna").mkdir(parents=True)
        _, replaced = native_session.launch(bot, "com.example.worker", tmp_path / "tmp", account)
        fresh = native_session.renew(bot, "com.example.worker", tmp_path / "tmp", account)["session_id"]
        now = datetime.now(timezone.utc)
        ages = {"recent": now, "stale": now - timedelta(days=2)}
        saves = [(bot / ".claude/session.md", legacy)]
        if own is not None:
            saves.append((handoff_file.session_owned(bot, replaced), own))
        for path, age in saves:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"---\nlast_updated: {_iso(ages[age])}\n---\ncontext\n")
        command = "/claudna:session resume --auto"
        launching = fresh if named else "11111111-1111-4111-8111-111111111111"
        payloads, text, events = _startup_block(tmp_path, bot, account, mode="fresh", command=command,
                                                session_id=launching, cli=test_cli)
        assert payloads == ([command] if sent else []) + ["set +H; Authored startup."]
        assert line in text
        judged = handoff_file.session_owned(bot, replaced) if named else bot / ".claude/session.md"
        assert [fields["handoff"] for _, fields in events] == ([] if sent else [str(judged)])

    @pytest.mark.parametrize("saved", [True, False], ids=["session-md", "no-session-md"])
    def test_a_start_that_was_not_told_which_handoff_to_judge_says_so_in_its_log(self, tmp_path, saved):
        """It judges .claude/session.md then. The event names that file for a session without one of its own too, and
        with no file there is no event, so only the log tells."""
        bot, account, cli = tmp_path / "bot", tmp_path / "account", tmp_path / "cli"
        (bot / ".claude").mkdir(parents=True)
        (account / "plugins/cache/Claudfather/claudna").mkdir(parents=True)
        cli.write_text("#!/bin/sh\necho 'why there is no answer' >&2\nexit 3\n")
        cli.chmod(0o755)
        checkpoint = bot / ".claude/session.md"
        if saved:
            checkpoint.write_text(f"---\nlast_updated: {_iso(datetime.now(timezone.utc))}\n---\ncontext\n")
        command = "/claudna:session resume --auto"
        payloads, text, events = _startup_block(tmp_path, bot, account, mode="fresh", command=command, cli=cli)
        assert (payloads, events) == (([command] if saved else []) + ["set +H; Authored startup."], [])
        assert text.splitlines()[:2] == [
            "why there is no answer",
            f"handoff_files: no answer from _handoff-files resume; reading {checkpoint} alone"]

    @pytest.mark.parametrize("age, command, reason", [
        pytest.param(timedelta(days=2), "/claudna:session resume --auto", "too_old", id="too-old"),
        pytest.param(timedelta(0), '/ab"sent:session', 'provider-absent:ab"sent', id="no-command"),
    ])
    def test_a_quote_or_a_backslash_in_what_an_event_names_does_not_spoil_it(self, tmp_path, age, command, reason):
        bot, account = tmp_path / 'a "quoted" and back\\slashed folder' / "bot", tmp_path / "account"
        (bot / ".claude").mkdir(parents=True)
        (account / "plugins/cache/Claudfather/claudna").mkdir(parents=True)
        checkpoint = bot / ".claude/session.md"
        checkpoint.write_text(f"---\nlast_updated: {_iso(datetime.now(timezone.utc) - age)}\n---\ncontext\n")
        _, _, events = _startup_block(tmp_path, bot, account, mode="fresh", command=command)
        assert [(kind, fields["reason"], fields["handoff"]) for kind, fields in events] == [
            ("resume_skipped", reason, str(checkpoint))]

    def test_a_handoff_that_is_too_old_is_on_the_record_with_its_age_and_the_limit(self, tmp_path, scratch_plane_env):
        """#1638: a manager reads there why a bot started with nothing. The limit is the one in force, whichever way
        its number was written."""
        bot = tmp_path / "local/f/runtime/bots/worker"
        (bot / ".claude").mkdir(parents=True)
        checkpoint = bot / ".claude/session.md"
        saved = datetime.now(timezone.utc) - timedelta(hours=1)
        checkpoint.write_text(f"---\nlast_updated: {_iso(saved)}\n---\ncontext\n")
        with _serving(tmp_path, scratch_plane_env) as socket:
            env = constructed_env(**scratch_plane_env(tmp_path, socket=socket), FLEET_NAME="f", BOT_ID="worker",
                                  BOT_DIR=bot, LOG=tmp_path / "startup.log", RESUME_MAX_AGE_S="0600")
            result = subprocess.run(
                ["/bin/bash", "-c", '. "$1"; set -Eeuo pipefail; fresh_session_resume fresh "$BOT_DIR" private worker'
                 ' "$LOG" 1', "_", str(LIB_COMMON)], env=env, capture_output=True, text=True, timeout=60)
        assert (result.returncode, result.stderr) == (0, "")
        [event] = [json.loads(line) for line in read_fleet_events(tmp_path).splitlines()]
        age = event["data"].pop("age_s")
        assert (event["type"], event["source"], event["bot"], event["data"]) == (
            "resume_skipped", "startup", "worker", {"reason": "too_old", "handoff": str(checkpoint), "limit_s": 600})
        assert 3600 <= age < 3600 + 60


class TestIsoToEpoch:
    def test_known_value(self):
        out, rc = _run('iso_to_epoch "$2"', "2026-05-15T14:30:00Z")
        assert rc == 0
        expected = int(datetime(2026, 5, 15, 14, 30, tzinfo=timezone.utc).timestamp())
        assert out == str(expected)

    def test_empty_is_error(self):
        out, rc = _run('iso_to_epoch "$2"', "")
        assert rc != 0
        assert out == ""


class TestHandoffEpoch:
    def test_prefers_last_updated_over_mtime(self, tmp_path):
        # last_updated is 2020; the file mtime is "now" — the field must win.
        f = _session_md(tmp_path, "s.md", "2020-01-01T00:00:00Z")
        out, rc = _run('session_md_handoff_epoch "$2"', str(f))
        assert rc == 0
        assert out == str(int(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()))


class TestBotIsManager:
    """F5 guard: MANAGER_TMUX == BOT_ID marks a manager (never auto-restarted)."""

    def _bot(self, tmp_path, name, conf):
        d = tmp_path / name
        d.mkdir()
        (d / "bot.conf").write_text(conf)
        return d

    def test_manager_with_inline_comment(self, tmp_path):
        d = self._bot(
            tmp_path,
            "ari",
            "export BOT_ID=ari\nexport MANAGER_TMUX=ari  # this bot is a manager\n",
        )
        _, rc = _run('bot_is_manager "$2"', str(d))
        assert rc == 0

    def test_worker(self, tmp_path):
        d = self._bot(
            tmp_path, "astrid", "export BOT_ID=astrid\nexport MANAGER_TMUX=ari\n"
        )
        _, rc = _run('bot_is_manager "$2"', str(d))
        assert rc == 1

    def test_worker_double_quoted(self, tmp_path):
        d = self._bot(tmp_path, "val", 'BOT_ID="valbot"\nMANAGER_TMUX="valmgr"\n')
        _, rc = _run('bot_is_manager "$2"', str(d))
        assert rc == 1


class TestSessionResumeCapability:
    """#1163 — the boot path must not inject a command that cannot resolve.

    ``start-bot.sh`` sent a hardcoded, plugin-qualified resume command on EVERY
    start of EVERY bot. Under ``plugins.include_defaults: false`` — a supported
    configuration — that plugin is never installed, so the keystroke was
    unresolvable on every boot, including on bots that never equipped
    ``restart``. There is no agent reading anything at that instant, so nothing
    can exercise judgement; the command resolves or it does not.

    The asymmetry below is the design: only a POSITIVE finding of absence
    suppresses the send. Injecting a command that does not resolve costs one
    visible wasted keystroke; failing to inject when we should have costs the
    session its context silently, which is the failure this closes.
    """

    _COMMAND = "/someplugin:session resume --auto"

    def _status(self, cmd: str, bot_dir: str = "", config_dir: str | None = None):
        pre = f'export CLAUDE_CONFIG_DIR="{config_dir}"; ' if config_dir else ""
        return _run(f'{pre}session_command_status "$2" "$3"', cmd, bot_dir)

    def _plugin_home(self, tmp_path: Path, plugin: str | None) -> str:
        home = tmp_path / "cfg"
        (home / "plugins" / "cache" / "SomeMarketplace").mkdir(parents=True)
        if plugin:
            (home / "plugins" / "cache" / "SomeMarketplace" / plugin).mkdir()
        return str(home)

    def test_installed_provider_injects(self, tmp_path):
        cfg = self._plugin_home(tmp_path, "someplugin")
        out, rc = self._status("/someplugin:session resume --auto", config_dir=cfg)
        assert (out, rc) == ("available", 0)

    def test_absent_provider_skips_and_names_it(self, tmp_path):
        # The #1163 configuration: the command's plugin is simply not installed.
        cfg = self._plugin_home(tmp_path, None)
        out, rc = self._status("/someplugin:session resume --auto", config_dir=cfg)
        assert rc == 1, "an unresolvable command must not be injected"
        assert out == "provider-absent:someplugin", "the skip must name the reason"

    def test_empty_command_disables_injection(self, tmp_path):
        cfg = self._plugin_home(tmp_path, "someplugin")
        out, rc = self._status("", config_dir=cfg)
        assert (out, rc) == ("no-command", 1)

    def test_undeterminable_command_still_injects(self, tmp_path):
        # Fail OPEN: a bare (non-plugin-qualified) command cannot be checked
        # against a plugin, and a silent non-injection is the worse error.
        cfg = self._plugin_home(tmp_path, "someplugin")
        out, rc = self._status("/somebareskill --auto", config_dir=cfg)
        assert (out, rc) == ("unverifiable", 0)

    def test_a_bot_equipped_skill_resolves_without_a_plugin(self, tmp_path):
        cfg = self._plugin_home(tmp_path, None)
        bot = tmp_path / "bot"
        (bot / ".claude" / "skills" / "mysession").mkdir(parents=True)
        out, rc = self._status("/mysession", str(bot), config_dir=cfg)
        assert (out, rc) == ("available", 0)

    @pytest.mark.parametrize("command, held, settings, answer", [
        pytest.param(_COMMAND, "One", _enabled(One=False), ("plugin-off:someplugin", 1), id="off"),
        pytest.param(_COMMAND, "One", _enabled(One=True), ("available", 0), id="on"),
        pytest.param(_COMMAND, "", _enabled(One=False), ("provider-absent:someplugin", 1), id="no-folder"),
        pytest.param(_COMMAND, "One", None, ("available", 0), id="no-settings-file"),
        pytest.param(_COMMAND, "One", _enabled(One=False) + " {", ("available", 0), id="broken-settings-file"),
        pytest.param(_COMMAND, "One", "{}", ("available", 0), id="no-plugin-named"),
        pytest.param(_COMMAND, "One", _enabled(One=False).replace("some", "awesome"), ("available", 0),
                     id="another-plugin-off"),
        pytest.param(_COMMAND, "One", _enabled(One="false"), ("available", 0), id="no-clear-off"),
        pytest.param(_COMMAND, "One Two", _enabled(One=False, Two=True), ("available", 0), id="one-of-two-on"),
        pytest.param(_COMMAND, "One Two", _enabled(One=False, Two=False), ("plugin-off:someplugin", 1),
                     id="two-off"),
        pytest.param(_COMMAND, "One Two", _enabled(One=False), ("available", 0), id="one-of-two-not-named"),
        pytest.param("/somebareskill --auto", "One", _enabled(One=False), ("unverifiable", 0), id="no-plugin"),
    ])
    def test_a_plugin_that_the_bots_own_settings_turn_off_is_not_there(
            self, tmp_path, command, held, settings, answer):
        """Its folder is in the profile, but this bot's session doesn't load it. The command names the plugin
        alone, the settings its marketplace too: one that is on, or that they don't name, is enough."""
        cfg = self._plugin_home(tmp_path, None)
        for marketplace in held.split():
            (Path(cfg) / "plugins/cache" / marketplace / "someplugin").mkdir(parents=True)
        bot = tmp_path / "bot"
        (bot / ".claude").mkdir(parents=True)
        if settings is not None:
            (bot / ".claude/settings.local.json").write_text(settings)
        assert self._status(command, str(bot), config_dir=cfg) == answer

    @pytest.mark.parametrize("launch", [
        "CLAUDE_FLAGS='--model made-up --plugin-dir /made/up/someplugin'",
        "CLAUDE_FLAGS=--plugin-url=https://example.com/someplugin.zip",
        "CLAUDE_FLAGS='--settings /made/up.json'",
        "CLAUDE_CODE_PLUGIN_DIRS=/made/up/someplugin",
    ], ids=["plugin-dir", "plugin-url", "settings", "plugin-dirs-variable"])
    def test_a_launch_with_plugins_or_settings_of_its_own_is_not_judged_by_the_file(self, tmp_path, launch):
        cfg = self._plugin_home(tmp_path, "someplugin")
        bot = tmp_path / "bot"
        (bot / ".claude").mkdir(parents=True)
        (bot / ".claude/settings.local.json").write_text(_enabled(SomeMarketplace=False))
        out = _run(f'export CLAUDE_CONFIG_DIR="{cfg}"; {launch}; session_command_status "$2" "$3"',
                   self._COMMAND, str(bot))
        assert out == ("available", 0)

    @pytest.mark.parametrize("where, text, answer", [
        pytest.param("cfg/skills/another/.claude-plugin/plugin.json", "{}", ("available", 0),
                     id="skills-of-the-profile"),
        pytest.param("bot/.claude/skills/another/.claude-plugin/plugin.json", "{}", ("available", 0),
                     id="skills-of-the-bot"),
        pytest.param("cfg/plugins/synced/made-up/another/.claude-plugin/plugin.json", "{}", ("available", 0),
                     id="synced"),
        pytest.param("cfg/settings.json", '{"env": {"CLAUDE_CODE_PLUGIN_DIRS": "/made/up/another"}}',
                     ("available", 0), id="settings-of-the-profile"),
        pytest.param("cfg/settings.json", "{", ("available", 0), id="broken-settings-of-the-profile"),
        pytest.param("bot/.claude/settings.json", '{"env": {"CLAUDE_CODE_PLUGIN_DIRS": "/made/up/another"}}',
                     ("plugin-off:someplugin", 1), id="settings-of-the-bot"),
        pytest.param("bot/.claude/skills/another/SKILL.md", "", ("plugin-off:someplugin", 1), id="a-plain-skill"),
        pytest.param("cfg/settings.json", _enabled(SomeMarketplace=True), ("plugin-off:someplugin", 1),
                     id="on-in-the-profile"),
    ])
    def test_a_plugin_that_can_come_from_another_place_is_not_judged_by_the_marketplaces_copy(
            self, tmp_path, where, text, answer):
        """While that copy is off, Claude Code loads one of the same name from there. Any plugin there is enough,
        whatever its name. A folder that the bot's own settings name is none: Claude Code doesn't take it from them."""
        cfg = self._plugin_home(tmp_path, "someplugin")
        bot = tmp_path / "bot"
        (bot / ".claude").mkdir(parents=True)
        (bot / ".claude/settings.local.json").write_text(_enabled(SomeMarketplace=False))
        (tmp_path / where).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / where).write_text(text)
        assert self._status(self._COMMAND, str(bot), config_dir=cfg) == answer

    def test_a_colon_in_a_later_argument_is_not_read_as_a_plugin(self, tmp_path):
        # Only the FIRST token can carry a plugin qualifier. Scanning the whole
        # string would read `note:` here as a plugin and skip a valid command.
        cfg = self._plugin_home(tmp_path, None)
        out, rc = self._status("/somebareskill --note foo:bar", config_dir=cfg)
        assert (out, rc) == ("unverifiable", 0)

    def test_both_session_verbs_route_through_one_predicate(self, tmp_path):
        """resume (boot) and handoff (bot handoff) share the helper, not a copy.

        The handoff is what a fresh session resumes from, so an unresolvable
        command there loses the context the fresh session needs. A second
        mechanism for the same question is how the two drift.
        """
        cfg = self._plugin_home(tmp_path, None)
        for const in ("_SESSION_RESUME_COMMAND_DEFAULT", "_SESSION_HANDOFF_COMMAND_DEFAULT"):
            cmd, rc = _run(f'printf "%s" "${const}"')
            assert rc == 0 and cmd, f"{const} is not defined"
            out, rc = self._status(cmd, config_dir=cfg)
            assert (out, rc) == ("provider-absent:claudna", 1), (
                f"{const} does not gate through the shared predicate"
            )


class TestBareVersusPluginAsymmetryIsDeliberate:
    """The two branches of ``session_command_status`` treat a MISS differently.

    They look inconsistent side by side, and a reviewer nearly filed the bare
    branch as a bug on exactly that reading. It is not a bug, and these tests
    exist so that anyone who reaches the same conclusion is stopped by a failing
    test rather than by whether they happened to read a comment.

    ============================================================
      command shape        skill/plugin missing   ->  behaviour
    ------------------------------------------------------------
      /plugin:verb         plugin not in cache    ->  SUPPRESS (rc 1)
      /bareword            no file under skills/  ->  INJECT   (rc 0)
    ============================================================

    The difference is *what a negative means*, not a lapse in consistency:

    - ``/plugin:verb`` names a plugin. A plugin absent from the cache is a
      POSITIVE finding of absence — we looked in the one place it could be and
      it was not there.
    - ``/bareword`` names no plugin, and the bare namespace includes Claude
      Code's own NATIVE commands (``/compact``, ``/clear`` and friends). Those
      have no filesystem representation under ``.claude/skills`` at ALL, so a
      miss is AMBIGUOUS — it cannot distinguish "no such command" from "a
      native command, which never has a file". Suppressing on it would silently
      refuse to send every native command a fleet ever configured.

    Hence the lookup is still worth doing (a hit is a real positive and upgrades
    ``unverifiable`` to ``available``) while a miss falls back to the helper's
    fail-open rule: only a positive finding of absence suppresses a send.
    """

    def _status(self, cmd: str, bot_dir: str = "", config_dir: str | None = None):
        pre = f'export CLAUDE_CONFIG_DIR="{config_dir}"; ' if config_dir else ""
        return _run(f'{pre}session_command_status "$2" "$3"', cmd, bot_dir)

    def _empty_plugin_cache(self, tmp_path: Path) -> str:
        home = tmp_path / "cfg"
        (home / "plugins" / "cache" / "SomeMarketplace").mkdir(parents=True)
        return str(home)

    # -- the protected branch -------------------------------------------------

    def test_bare_command_missing_from_skills_dir_still_injects(self, tmp_path):
        """A bare command whose name is absent under ``.claude/skills`` INJECTS.

        This is the case the guarding comment protects and the one no other test
        reaches: a bot_dir IS supplied (so the lookup actually runs) and the
        skill is NOT there (so the negative is available to act on). The helper
        deliberately does not act on it.
        """
        cfg = self._empty_plugin_cache(tmp_path)
        bot = tmp_path / "bot"
        (bot / ".claude" / "skills").mkdir(parents=True)  # exists, but empty

        out, rc = self._status("/compact", str(bot), config_dir=cfg)

        assert (out, rc) == ("unverifiable", 0), (
            "\n"
            "A bare /command that is ABSENT from .claude/skills must still be injected\n"
            "(status 'unverifiable', rc 0). This test got "
            f"{(out, rc)!r} instead.\n"
            "\n"
            "If you just made this branch suppress on a miss so it matches the\n"
            "plugin-qualified branch above it: that symmetry is the bug, not the fix.\n"
            "\n"
            "  A bare /word does NOT name a plugin, and the bare namespace includes\n"
            "  Claude Code's own NATIVE commands -- /compact, /clear and friends --\n"
            "  which have NO filesystem representation under .claude/skills at all.\n"
            "  So a miss there cannot tell 'no such command' apart from 'a native\n"
            "  command, which never has a file'. It is an AMBIGUOUS negative, not a\n"
            "  finding of absence.\n"
            "\n"
            "  Suppressing on it would silently stop sending every native command a\n"
            "  fleet ever configured -- and silence is exactly the failure mode\n"
            "  #1163 was opened to close. Only a POSITIVE finding of absence may\n"
            "  suppress a send; 'I could not tell' sends and says so.\n"
            "\n"
            "The plugin branch may suppress because a plugin missing from the cache\n"
            "IS a positive finding. See the contrasting test in this class.\n"
        )

    def test_the_lookup_is_still_worth_doing_a_hit_upgrades_the_status(self, tmp_path):
        """The miss is ignored, but a HIT is not — otherwise drop the lookup.

        This is what keeps the branch from collapsing into an unconditional
        'unverifiable': a present skill is a real positive and must report
        'available'. If someone deletes the lookup as dead code because the miss
        is ignored, this fails.
        """
        cfg = self._empty_plugin_cache(tmp_path)
        bot = tmp_path / "bot"
        (bot / ".claude" / "skills" / "mysession").mkdir(parents=True)

        out, rc = self._status("/mysession", str(bot), config_dir=cfg)

        assert (out, rc) == ("available", 0), (
            "A bare /command that IS present under .claude/skills must report "
            "'available', not 'unverifiable'. The skills lookup on this branch is "
            "not dead code: the miss is ignored, but the HIT is load-bearing. "
            "Removing the lookup would lose a real positive."
        )

    # -- the contrasting branch, so the asymmetry reads as a pair -------------

    def test_plugin_command_missing_from_cache_suppresses(self, tmp_path):
        """The SAME shape of miss on the plugin branch DOES suppress.

        Deliberately adjacent to the bare-command test above: the two are only
        coherent as a pair. Read alone, either one looks like the other's bug.
        """
        cfg = self._empty_plugin_cache(tmp_path)
        bot = tmp_path / "bot"
        (bot / ".claude" / "skills").mkdir(parents=True)

        out, rc = self._status("/someplugin:session resume", str(bot), config_dir=cfg)

        assert (out, rc) == ("provider-absent:someplugin", 1), (
            "\n"
            "A plugin-qualified command whose plugin is NOT in the cache must be\n"
            f"suppressed (rc 1) and must name the plugin. Got {(out, rc)!r}.\n"
            "\n"
            "If you just made this branch fail open so it matches the bare-command\n"
            "branch: that symmetry is also wrong, in the opposite direction.\n"
            "\n"
            "  A plugin-qualified command NAMES the plugin it needs. The cache is\n"
            "  the one place that plugin could be, so absent-from-cache is a\n"
            "  POSITIVE finding of absence -- unlike a bare /word, where a miss is\n"
            "  ambiguous because native commands have no files at all.\n"
            "\n"
            "  Injecting here would fire a keystroke that provably cannot resolve,\n"
            "  on every boot of every bot, under a SUPPORTED configuration\n"
            "  (plugins.include_defaults: false). That is #1163.\n"
        )

    def test_the_two_branches_disagree_on_the_same_input_shape(self, tmp_path):
        """Pin the asymmetry itself, so symmetrizing EITHER side fails here too.

        The per-branch tests above can each be made to pass by 'fixing' the
        other branch. This one cannot: it asserts the two branches return
        DIFFERENT rcs for the same miss, which is the actual invariant.
        """
        cfg = self._empty_plugin_cache(tmp_path)
        bot = tmp_path / "bot"
        (bot / ".claude" / "skills").mkdir(parents=True)

        _, bare_rc = self._status("/notinstalled", str(bot), config_dir=cfg)
        _, plugin_rc = self._status("/notinstalled:verb", str(bot), config_dir=cfg)

        assert (bare_rc, plugin_rc) == (0, 1), (
            "\n"
            "The two branches of session_command_status MUST disagree here, and "
            f"got bare={bare_rc} plugin={plugin_rc}.\n"
            "\n"
            "Same shape of input -- a name that resolves to nothing on disk -- and\n"
            "the correct answers are opposite:\n"
            "\n"
            "  bare   /notinstalled       -> rc 0, INJECT   (ambiguous negative:\n"
            "                                native commands have no files)\n"
            "  plugin /notinstalled:verb  -> rc 1, SUPPRESS (positive finding:\n"
            "                                the cache is the only place it lives)\n"
            "\n"
            "If both are 0 you removed a real guard and re-opened #1163. If both\n"
            "are 1 you will silently stop sending native commands. The asymmetry\n"
            "is the design.\n"
        )
