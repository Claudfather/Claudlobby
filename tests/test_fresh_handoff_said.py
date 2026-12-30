"""A fresh restart says, before the stop, whether the new session will be told to read the saved handoff (#1638).

The rule is the start's own: the first tests ask both of them, with the real scripts. The others run the command over
the stand-in computer of tests/test_bot_operations.py. No bot is started or stopped.
"""
from datetime import datetime, timedelta, timezone
import io
import os
import subprocess
import sys

import pytest

from claudlobby import bot_operations, handoff_file, native_session
from claudlobby.__main__ import main
from claudlobby.supervision_inventory import Adapter
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _worker_cli
from tests.test_fresh_restart import _REQUESTING_CLI, _as_generated
from tests.test_lossless_restart import LIB_COMMON, _enabled, _iso

_SETTINGS = ("RESUME_MAX_AGE_S", "SESSION_RESUME_COMMAND", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_PLUGIN_DIRS")


def _bot(tmp_path, age, *settings, env_file=None):  # noqa: F811
    """A bot's folder with its settings and, unless ``age`` is None, a handoff saved that long ago."""
    bot, account = tmp_path / "bot", tmp_path / "account"
    for folder in (bot / ".claude", bot / "data", bot / "logs", account / "plugins/cache/Claudfather/claudna"):
        folder.mkdir(parents=True)
    # As the composer writes it: a value that is there already stays.
    command = 'export SESSION_RESUME_COMMAND="${SESSION_RESUME_COMMAND-/claudna:session resume --auto}"'
    (bot / "bot.conf").write_text("\n".join((f"export CLAUDE_CONFIG_DIR={account}", *settings, command)) + "\n")
    if env_file is not None:
        (bot / ".env").write_text(env_file)
    if age is not None:
        _save(bot / ".claude/session.md", age)
    return bot


def _save(path, age):
    path.write_text(f"---\nlast_updated: {_iso(datetime.now(timezone.utc) - age)}\n---\n")


def _the_start_sends(bot, session="", cli=None):
    """The resume command that a start of this bot sends for the same handoff; "" when it sends none."""
    script = ('. "$1"; BOT_DIR="$2"; load_bot_conf "$2"; source_env_tiered; _startup_send() { printf %s "$8"; }; '
              'emit_fleet_event() { :; }; fresh_session_resume fresh "$2" socket session "$2/logs/startup.log" 1 "$3"')
    env = {key: value for key, value in os.environ.items() if key not in (*_SETTINGS, "CLAUDLOBBY_CLI")}
    if cli is not None:
        env["CLAUDLOBBY_CLI"] = str(cli)
    return subprocess.run(["/bin/bash", "-c", script, "_", str(LIB_COMMON), str(bot), session], env=env, text=True,
                          capture_output=True, timeout=60, check=True).stdout


@pytest.mark.parametrize("age, settings, said", [
    pytest.param(timedelta(hours=2), (), "read", id="recent"),
    pytest.param(timedelta(days=2), (), "too_old", id="old"),
    pytest.param(timedelta(hours=2), ("export RESUME_MAX_AGE_S=60",), "too_old", id="old-by-the-bots-own-limit"),
    pytest.param(timedelta(days=2), ("export RESUME_MAX_AGE_S=999999",), "read", id="recent-by-the-bots-own-limit"),
    pytest.param(timedelta(hours=2), ("export SESSION_RESUME_COMMAND=",), "no_command", id="no-command"),
    pytest.param(timedelta(hours=2), ("export SESSION_RESUME_COMMAND=/absent:session",), "no_command", id="no-plugin"),
    pytest.param(None, (), "none", id="nothing-saved"),
])
def test_the_answer_before_the_stop_is_the_one_the_start_gives(tmp_path, monkeypatch, age, settings, said):  # noqa: F811
    """By the settings of the bot that restarts: those in the caller's own environment do not count."""
    bot = _bot(tmp_path, age, *settings)
    for name, value in zip(_SETTINGS, ("1", "", str(tmp_path / "another-account"))):
        monkeypatch.setenv(name, value)
    asked = Adapter().call("svc_bot_fresh_handoff", bot, bot / ".claude/session.md")
    assert asked.returncode == 0, asked.stderr
    verdict, seconds = asked.stdout.rstrip("\n").split("\t")
    assert verdict == said
    assert seconds == "" if age is None else 0 <= int(seconds) - age.total_seconds() < 60
    assert bool(_the_start_sends(bot)) == (said == "read")


@pytest.mark.parametrize("age, line, said", [
    pytest.param(timedelta(hours=2), "RESUME_MAX_AGE_S=60", "too_old", id="limit"),
    pytest.param(timedelta(hours=2), "SESSION_RESUME_COMMAND=/absent:session", "no_command", id="command"),
])
def test_a_setting_in_an_env_file_counts_for_both(tmp_path, age, line, said):  # noqa: F811
    bot = _bot(tmp_path, age, env_file=f"{line}\n")
    assert bot_operations._fresh_handoff(Adapter(), bot)[0] == said
    assert _the_start_sends(bot) == ""


@pytest.mark.parametrize("settings, said", [
    pytest.param((), "no_command", id="off"),
    pytest.param(("CLAUDE_FLAGS='--plugin-dir /made/up/claudna'",), "read", id="given-at-the-launch"),
])
def test_both_know_a_plugin_that_the_bot_has_off(tmp_path, monkeypatch, settings, said):  # noqa: F811
    """By the bot's own launch: a plugin folder in the caller's environment is not the bot's."""
    bot = _bot(tmp_path, timedelta(hours=2), *settings)
    (bot / ".claude/settings.local.json").write_text(_enabled("claudna", Claudfather=False))
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_DIRS", "/made/up/claudna")
    assert bot_operations._fresh_handoff(Adapter(), bot)[0] == said
    assert bool(_the_start_sends(bot)) == (said == "read")


@pytest.mark.parametrize("own, said", [("a folder", "read"), ("a link", "unknown")], ids=["its-own", "not-checkable"])
def test_both_look_at_what_the_ending_session_saved_and_neither_promises_what_it_cannot_check(
        tmp_path, test_cli, own, said):  # noqa: F811
    """The session's own handoff (#2924). A folder on the way to it that is a link is not read past."""
    bot = _bot(tmp_path, None)
    _, ending = native_session.launch(bot, "com.example.worker", tmp_path / "tmp", tmp_path / "account")
    saved = handoff_file.session_owned(bot, ending)
    kept = saved.parent if own == "a folder" else tmp_path / "elsewhere"
    kept.mkdir(parents=True)
    _save(kept / saved.name, timedelta(hours=2))
    if own == "a link":
        saved.parent.parent.mkdir(parents=True)
        saved.parent.symlink_to(kept)
    assert bot_operations._fresh_handoff(Adapter(), bot)[0] == said
    new = native_session.renew(bot, "com.example.worker", tmp_path / "tmp", tmp_path / "account")["session_id"]
    assert bool(_the_start_sends(bot, new, test_cli)) == (said == "read")


def test_a_look_that_hangs_is_given_up(tmp_path, monkeypatch):  # noqa: F811
    bot = _bot(tmp_path, timedelta(hours=2), "sleep 8")
    monkeypatch.setattr(bot_operations, "_FRESH_LOOK_S", 1)
    assert bot_operations._fresh_handoff(Adapter(), bot) == ("unknown", None)


@pytest.fixture
def worker(cold, monkeypatch, capsys):  # noqa: F811
    return _worker_cli(cold, monkeypatch, capsys)


@pytest.mark.parametrize("found, words", [
    ("read\t7500", "the new session will be told to read the saved handoff, which is 2 hours old"),
    ("too_old\t259200", "the new session starts with nothing: the saved handoff is 3 days old, too old to be read"),
    ("no_command\t60", "the new session starts with nothing: the saved handoff is 1 minute old, "
                       "but this bot has no working command to read it"),
    ("none\t", "the new session starts with nothing: there is no saved handoff to read"),
    ("", "it could not be checked whether the new session will be told to read a saved handoff; if there is one, "
         "the RESUME line in its startup.log says what became of it"),
], ids=["read", "too-old", "no-command", "none", "unknown"])
def test_a_fresh_restart_says_it_before_the_stop_and_again_in_its_answer(worker, monkeypatch, capsys, found, words):
    worker.native.saved_handoff, call, before = found, worker.native.call, []

    def noted(function, *args, **how):
        if function == "svc_bot_enroll_exact":  # the call that ends the old session
            before.append(capsys.readouterr().err)
        return call(function, *args, **how)
    monkeypatch.setattr(worker.native, "call", noted)
    assert main(["--root", str(worker.root), "bot", "restart", "worker", "--fresh"]) == 0
    assert before == [f"example/worker: {words}.\n"]
    assert f"restarted into a fresh session; readiness=bridge_ready; {words}." in capsys.readouterr().out


@pytest.mark.parametrize("found, data", [
    ("read\t7500", {"saved_handoff": "read", "saved_handoff_age_s": 7500}),
    ("none\t", {"saved_handoff": "none"}),
    ("something else", {"saved_handoff": "unknown"}),
    (None, {"saved_handoff": "unknown"}),
], ids=["read", "none", "no-known-word", "no-answer"])
def test_programs_get_the_word_and_the_age_and_a_look_that_fails_stops_nothing(worker, monkeypatch, found, data):
    worker.native.saved_handoff, call = found, worker.native.call

    def silent(function, *args, **how):
        if function == "svc_bot_fresh_handoff" and found is None:
            raise subprocess.TimeoutExpired([function], 10)
        return call(function, *args, **how)
    monkeypatch.setattr(worker.native, "call", silent)
    done = worker.call("bot", "restart", "worker", "--fresh")["data"]
    assert done["state"] == "running" and worker.native.actions == ["start"]
    assert {key: value for key, value in done.items() if key.startswith("saved_handoff")} == data


@pytest.mark.parametrize("closed", [None, io.StringIO()], ids=["none", "closed"])
def test_with_no_way_to_say_it_before_the_restart_goes_on(worker, monkeypatch, closed):
    if closed is not None:
        closed.close()
    monkeypatch.setattr(sys, "stderr", closed)
    done = worker.call("bot", "restart", "worker", "--fresh")["data"]
    assert done["state"] == "running" and done["saved_handoff"] == "read"


def test_a_plain_restart_asks_and_says_nothing_of_it(worker, capsys):
    done = worker.call("bot", "restart", "worker")["data"]
    assert not [key for key in done if key.startswith("saved_handoff")]
    assert "svc_bot_fresh_handoff" not in worker.native.calls


def test_a_bots_own_fresh_restart_has_it_in_the_answer_that_comes_before_the_stop(tmp_path):  # noqa: F811
    bot = _bot(tmp_path, timedelta(seconds=20))
    asking = _REQUESTING_CLI.replace("print(answer.handoff,", "print(answer.saved_handoff, answer.saved_handoff_age_s,")
    asked = subprocess.run([sys.executable, "-c", asking, str(tmp_path), str(bot), "1"],
                           capture_output=True, text=True, timeout=60)
    assert asked.returncode == 0, asked.stderr
    word, seconds = asked.stdout.split()
    assert word == "read" and 20 <= int(seconds) < 80


def test_a_bot_that_restarts_itself_is_told_that_its_restart_is_requested(worker, monkeypatch, capsys):
    """Nothing is checked at that moment, and neither is it when a stop is taken back: the two are told apart."""
    _as_generated(monkeypatch, worker, "worker")
    monkeypatch.setattr(bot_operations, "_schedule_self_restart", lambda **_: bot_operations.BotLifecycleResult(
        "example", "worker", None, "", "requested", False, "not_checked", "native_session", request_id="r",
        log_path="log"))
    assert main(["--root", str(worker.root), "bot", "restart", "worker"]) == 0
    assert "example/worker: self restart requested; request=r; final outcome in log." in capsys.readouterr().out


def test_a_bots_own_fresh_restart_reads_it_to_the_bot(worker, monkeypatch, capsys):
    _as_generated(monkeypatch, worker, "worker")
    monkeypatch.setattr(bot_operations, "_schedule_self_restart", lambda **_: bot_operations.BotLifecycleResult(
        "example", "worker", None, "", "requested", False, "not_checked", "fresh_session", request_id="r",
        log_path="log", saved_handoff="read", saved_handoff_age_s=59))
    assert main(["--root", str(worker.root), "bot", "restart", "worker", "--fresh"]) == 0
    assert ("self restart into a fresh session requested; the new session will be told to read the saved handoff, "
            "which is 59 seconds old; request=r;") in capsys.readouterr().out
