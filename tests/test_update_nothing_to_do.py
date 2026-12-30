"""`host update apply` without a commit, when an update would change nothing: no bot is stopped.

The look is the real one: the real render of the published team, and the real files of its bots. Only the sessions
are stand-ins, since no bot runs here.
"""

import json
import os
import subprocess
from pathlib import Path
from time import perf_counter, sleep, time

import pytest
import yaml

from claudlobby import connector_changes, directory, env_tiers, git_update as updater, nothing_to_do, update_entry
from claudlobby.projects_edit import _render
from claudlobby.git_update import read_update
from tests.prepared_computer import put_back, saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _config, _second
from tests.test_update_addition import _boots_again, _computer
from tests.test_team_add import _package

_REAL_LEVELS, _RESERVE_S = env_tiers.read_tiers, nothing_to_do._START_S
CHECKING = "Checking whether there is anything to do. This can take a few minutes, and no bot is stopped for it."


@pytest.fixture
def case(tmp_path, monkeypatch):
    """A computer whose one team runs what was published last. `sessions` says how each bot is seen."""
    def published(folder, patch):
        # The original render and the update must observe the same four levels.
        computer = _computer(folder, patch)
        patch.setattr(env_tiers, "read_tiers", _REAL_LEVELS)
        _boots_again(computer)
        return computer

    case = put_back("all switch levels", published, monkeypatch)
    package = _package(case)
    resolve = directory.resolve_paths
    monkeypatch.setattr(directory, "resolve_paths", lambda **asked: resolve(**{**asked, "package": package}))
    monkeypatch.setattr(directory, "is_generated_caller", lambda: False)
    monkeypatch.setattr(env_tiers, "read_tiers", _REAL_LEVELS)  # the prepared computer knows only two of the four
    monkeypatch.setattr(nothing_to_do, "_START_S", 0)  # its files are only seconds old
    case.sessions = {}
    monkeypatch.setattr(nothing_to_do, "observe_sessions", lambda found, _deadline: {
        (context.fleet.name, bot): (case.sessions.get(bot, "ready"), lambda: None)
        for context in found.contexts for bot in context.fleet.bots})
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    case.link = case.root / "state/bin/claude"  # the one that every bot starts through
    case.link.parent.mkdir(parents=True, exist_ok=True)
    case.link.symlink_to(claude)
    case.claude, case.team = claude, next(iter(_config(case)["fleets"]))
    context = directory.published_directory(case.root).contexts[0]
    case.bots, case.folder = sorted(context.fleet.bots), context.paths.bot_runtime
    for bot in case.bots:
        _started(case, bot)
    return case


def _started(case, bot, ago=0):
    """The bot's last start: now, so after every change until here, or that many seconds ago."""
    sleep(0.02)  # the times of a file move in small steps
    stamp = case.folder(bot) / ".tmux-env"
    stamp.write_text("made up\n")
    if ago:
        os.utime(stamp, (time() - ago,) * 2)


def _account():
    """The folder of the Claude account that the made-up team runs with, as its file names it."""
    return Path(os.environ["HOME"]) / "account"


def _look(case):
    return nothing_to_do.something_to_do(case.root)


def _bots(case):
    """The second half of the look alone, without the render."""
    return next((why for _bot, why in nothing_to_do.behind(directory.published_directory(case.root))), None)


def _apply(case, target=None):
    return updater.apply_or_continue(case.installation, target=target, from_prepared_remote=True)


@pytest.fixture
def newest(case, tmp_path, monkeypatch):
    """The source has no newer version, and the installed application answers in this process."""
    from tests.test_update_operation import _reads_the_levels, _recorded_source

    _reads_the_levels(monkeypatch)
    _recorded_source(case, tmp_path)
    case.newest = updater._head(case.installation)
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda _installation, asked: asked or case.newest)
    monkeypatch.setattr(updater, "_application_environment", lambda *_: dict(os.environ))  # this computer has no Python
    run = subprocess.run
    case.looks = []

    def answers(command, *args, **options):
        if command[-1:] != ["something-to-do"]:
            return run(command, *args, **options)
        case.looks.append(command)
        said = _look(case)
        return subprocess.CompletedProcess(command, 0, json.dumps(said), "")
    monkeypatch.setattr(updater.subprocess, "run", answers)
    return case


# What `apply` does with the answer

def test_apply_with_nothing_to_do_stops_nobody_and_says_so(newest, capsys):
    before, dispatched = read_update(newest.installation), list(newest.dispatches)
    result = _apply(newest)
    assert result["dispatch"] == "nothing_to_do" and "job" not in result
    assert result["message"] == (
        "Nothing to do: every running bot already has this version and the newest settings and keys, so none was "
        "stopped. To restart them all anyway, for example for a new sign-in or plugin: claudlobby host update apply "
        f"{newest.newest}")
    assert read_update(newest.installation) == before and newest.dispatches == dispatched
    said = capsys.readouterr()
    assert CHECKING in said.err.splitlines() and "So the update goes on." not in said.err and said.out == ""


def test_a_person_and_a_script_get_the_same_answer_and_exit_0(newest, monkeypatch, capsys):
    command = ["--root", str(newest.root), "host", "update", "apply"]
    monkeypatch.setattr(updater.runpy, "run_path", _with_installation(newest))
    said = {}
    for person in (True, False):
        with monkeypatch.context() as patch:
            patch.setattr(updater.sys.stdout, "isatty", lambda person=person: person, raising=False)
            assert updater.main(command) == 0
        said[person] = capsys.readouterr().out
    shown = json.loads(said[False])
    assert shown["dispatch"] == "nothing_to_do" and said[True] == shown["message"] + "\n"


def _with_installation(case):
    real = updater.runpy.run_path

    def run_path(path, run_name):
        if run_name != "_stable_installation":
            return real(path, run_name=run_name)
        return {"read_installation": lambda _directory: case.installation, "_update_route": lambda _argv: None}
    return run_path


def test_a_named_commit_always_runs(newest):
    """The way to restart every bot on purpose, and the only form that the setup script uses."""
    assert _apply(newest, newest.newest)["job"] == {"dispatch": "started"}
    assert newest.looks == []


def test_a_newer_version_is_taken_without_a_look(newest):
    newest.newest = newest.add_target("Newer")
    assert _apply(newest)["job"] == {"dispatch": "started"}
    assert newest.looks == [] and read_update(newest.installation)["target"] == newest.newest


def test_something_to_do_is_named_and_the_update_goes_on(newest, capsys):
    newest.sessions[newest.bots[0]] = "unknown"
    assert _apply(newest)["job"] == {"dispatch": "started"}
    assert (f"{newest.team}/{newest.bots[0]} could not be looked at. So the update goes on.\n"
            in capsys.readouterr().err)


@pytest.mark.parametrize("answer", ["no answer", "refused", "a number"])
def test_a_look_that_fails_holds_no_update_back(newest, monkeypatch, capsys, answer):
    run = updater.subprocess.run

    def fails(command, *args, **options):
        if command[-1:] != ["something-to-do"]:
            return run(command, *args, **options)
        if answer == "no answer":
            raise subprocess.TimeoutExpired(command, options["timeout"])
        if answer == "refused":
            raise subprocess.CalledProcessError(6, command, stderr="the reason\n")
        return subprocess.CompletedProcess(command, 0, "7", "")
    monkeypatch.setattr(updater.subprocess, "run", fails)
    assert _apply(newest)["job"] == {"dispatch": "started"}
    said = capsys.readouterr().err
    assert "Whether there is anything to do could not be found out: " in said and "So the update goes on." in said
    assert ("the reason" in said) is (answer == "refused")


def test_an_update_that_left_something_down_is_not_looked_at(newest):
    """It goes on with that update, as before."""
    with updater.UpdateStore(newest.installation) as store:
        record = store.load()
        record["health_errors"] = {"bot:web-app/lead": "it is down"}
        store.save(record)
    _apply(newest)
    assert newest.looks == []


def test_a_finished_record_that_is_not_settled_is_not_looked_at(newest):
    """A change that was refused says nothing about the update before it, which can have left something down."""
    with updater.UpdateStore(newest.installation) as store:
        record = store.load()
        record["config_committed"] = False
        store.save(record)
    assert not updater._pending(record) and record["target"] == newest.newest
    # Neither a no-op nor publication is safe without proof of the previous local inputs.
    runs = list(newest.dispatches)
    with pytest.raises(updater.UpdateError, match="cannot verify local inputs"):
        _apply(newest)
    assert newest.looks == [] and newest.dispatches == runs
    assert read_update(newest.installation)["request_id"] == record["request_id"]


def test_an_update_that_has_not_seen_a_bot_it_told_to_start_is_not_settled(case):
    """Bots are all told to start before the first one is looked at. An update that is cut off in between can't say
    whether they run, so `apply` goes on with it and never says that there is nothing to do."""
    record = read_update(case.installation)
    assert updater.settled_update(record) and not updater._pending(record)
    bot = next(row for row in record["consumers"].values() if row["intent"].get("bot_binding"))
    bot.pop("restore_error", None)
    record["phase"], bot["restore"] = "restore", "pending"
    assert updater._not_looked_at(bot) and record["health_errors"] == {}
    assert updater._pending(record) and not updater.settled_update(record)


def test_the_installed_application_answers_the_updater(case, monkeypatch, capsys):
    monkeypatch.setattr(update_entry, "read_installation", lambda _directory: case.installation)
    assert update_entry.main([str(case.installation.directory), "something-to-do"]) == 0
    assert json.loads(capsys.readouterr().out) is None


# What counts as something to do: the files

def test_a_changed_team_file_is_something_to_do(case):
    path = Path(_config(case)["fleets"][case.team]["manifest"])
    path.write_text(path.read_text() + "# a note\n")
    assert _look(case) == f"The team {case.team} changed since the last update."


def test_a_changed_setting_of_the_restart_notice_is_something_to_do(case, monkeypatch):
    """No generated file has its unit, so only what the last update did about it can tell."""
    last = read_update(case.installation)
    assert last["restart_notice"]["on"] is True and _look(case) is None
    monkeypatch.setattr(nothing_to_do, "read_update",
                        lambda _installation: {**last, "restart_notice": {"on": False, "job": "off"}})
    assert _look(case) == "The setting of update-restart-notice changed since the last update."


def test_a_team_file_that_nobody_added_is_something_to_do(case):
    for path, content in _second(case).items():
        Path(path).parent.mkdir(parents=True)
        Path(path).write_bytes(content)
    assert _look(case) == "The files on this computer changed since the last update."


def test_only_a_generated_file_changed_by_hand_is_something_to_do(case):
    """The team files say the same as before, so only the disk shows it. What a running bot writes itself is none:
    `composed.json` carries its time, and a Telegram bot writes its own `access.json`."""
    for row in _config(case)["owned_outputs"]:
        if Path(row["target"]).name in ("composed.json", "access.json"):
            Path(row["target"]).write_text("{}\n")
    assert _look(case) is None
    path = case.folder(case.bots[0]) / "CLAUDE.md"
    content, mode = path.read_bytes(), path.stat().st_mode & 0o777
    for change in (lambda: path.write_bytes(content + b"by hand\n"), path.unlink, lambda: path.chmod(mode ^ 0o040)):
        change()
        assert _look(case) == f"An update would write {path} anew."
        path.write_bytes(content)
        path.chmod(mode)


def test_a_bot_conf_that_is_gone_is_something_to_do(case):
    """`host doctor` sends a bot with no bot.conf to `host update apply` (#944): the update must write it."""
    path = case.folder(case.bots[0]) / "bot.conf"
    path.unlink()
    assert _look(case) == f"An update would write {path} anew."


# The bots: what one reads only when it starts

def _env_files(case, bot):
    return {"home": Path(os.environ["HOME"]) / ".env", "computer": case.root / ".env",
            "team": case.root / "local" / case.team / ".env", "bot": case.folder(bot) / ".env"}


def test_a_bot_that_started_before_an_env_file_changed_is_something_to_do(case):
    """At each level. The file's times say so: no key is compared for it, and none is shown."""
    bot = case.bots[0]
    for path in _env_files(case, bot).values():
        path.write_text("SOME_KEY=made-up-value\n")
        os.utime(path, (1, 1))  # a copy, or a file moved here, can keep an old time of its own
        assert _bots(case) == f"{case.team}/{bot} started before {path} last changed."
        case.sessions = dict.fromkeys(case.bots, "absent")
        assert _bots(case) is None, "a bot that does not run has nothing old"
        case.sessions = {}
        for one in case.bots:
            _started(case, one)
        assert _bots(case) is None, "they started later"


def test_a_file_that_changed_shortly_before_the_start_is_something_to_do(case, monkeypatch):
    """A start reads the `.env` files twice, first before it writes its stamp. What an update writes is there before,
    and Claude Code's settings are read by the session alone."""
    path, bot = _env_files(case, case.bots[0])["home"], case.bots[0]
    path.write_text("SOME_KEY=made-up-value\n")
    (_account() / "settings.json").write_text("{}\n")
    for one in case.bots:
        _started(case, one)
    assert _bots(case) is None
    monkeypatch.setattr(nothing_to_do, "_START_S", _RESERVE_S)
    assert _bots(case) == f"{case.team}/{bot} started before {path} last changed."
    monkeypatch.setattr(nothing_to_do, "_read_at_start", lambda *_: [])
    assert _bots(case) is None


def test_a_bot_that_started_before_claudes_own_settings_changed_is_something_to_do(case, tmp_path, monkeypatch):
    """The account's, those in the bot's folder, and what an administrator sets for the whole computer."""
    bot, account, managed = case.bots[0], _account(), tmp_path / "all/managed-settings.json"
    for module in (nothing_to_do, connector_changes):
        monkeypatch.setattr(module, "managed_settings_path", lambda: managed, raising=False)
    for path in (account / "settings.json", account / "CLAUDE.md", case.folder(bot) / ".claude/settings.json", managed,
                 managed.with_name("CLAUDE.md"), managed.with_name("managed-mcp.json"),
                 managed.with_name("managed-settings.d") / "10-one.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        assert _bots(case) == f"{case.team}/{bot} started before {path} last changed."
        for one in case.bots:
            _started(case, one)
        assert _bots(case) is None, "they started later"


def test_a_start_that_only_sets_the_mode_of_the_channels_token_file_changed_nothing(case, tmp_path, monkeypatch):
    """The Telegram plugin does that at every start, after the stamp, also when the mode stays the same."""
    token, bot = tmp_path / "channel.env", case.bots[0]
    token.write_text("TELEGRAM_BOT_TOKEN=made-up-value\n")
    token.chmod(0o600)
    monkeypatch.setattr(nothing_to_do, "telegram_handle", lambda _bot: "made_up_bot")
    monkeypatch.setattr(nothing_to_do, "_channel_file", lambda _bot: token)
    for one in case.bots:
        _started(case, one)
    sleep(0.02)
    before = token.stat().st_ctime
    token.chmod(0o600)
    assert token.stat().st_ctime > before and _bots(case) is None
    token.write_text("TELEGRAM_BOT_TOKEN=another-made-up-value\n")
    assert _bots(case) == f"{case.team}/{bot} started before {token} last changed."


def test_a_bot_that_cannot_be_seen_is_something_to_do(case, monkeypatch):
    first, last = case.bots[0], case.bots[-1]
    case.sessions[last] = "unknown"
    assert _bots(case) == f"{case.team}/{last} could not be looked at."
    case.sessions.clear()
    (case.folder(last) / ".tmux-env").unlink()
    assert _bots(case) == f"{case.team}/{last} could not be looked at.", "no start left its stamp"
    _started(case, last)
    assert _bots(case) is None
    monkeypatch.setattr(nothing_to_do, "_claude", lambda *_: None)
    assert _bots(case) == f"{case.team}/{first} could not be looked at.", "its Claude Code was not found"


def test_a_clock_that_ran_backwards_is_something_to_do(case, monkeypatch):
    """The bot then seems to start later than now, and no time here says what came first."""
    last = case.bots[-1]
    now = (case.folder(last) / ".tmux-env").stat().st_mtime
    monkeypatch.setattr(nothing_to_do, "time", lambda: now + 0.01)
    assert _bots(case) is None
    monkeypatch.setattr(nothing_to_do, "time", lambda: now - 0.01)
    assert _bots(case) == f"{case.team}/{last} could not be looked at."


def test_an_env_file_that_cannot_be_read_is_something_to_do(case):
    """It may name another file that the start reads."""
    last = case.bots[-1]
    level = _env_files(case, last)["bot"]
    level.write_bytes(b"SOME_KEY=\xff\n")
    _started(case, last)
    assert _bots(case) == f"{case.team}/{last} could not be looked at."
    level.write_text("SOME_KEY=made-up-value\n")
    _started(case, last)
    assert _bots(case) is None


def test_a_bot_left_running_over_an_earlier_change_is_something_to_do(case, monkeypatch):
    """The file is as it was published, and the bot started before that."""
    bot = case.bots[0]
    monkeypatch.setattr(nothing_to_do, "_read_at_start", lambda *_: [])
    _started(case, bot, ago=1_000)
    assert _bots(case).startswith(f"{case.team}/{bot} started before {case.folder(bot)}/")


def test_a_newer_claude_code_is_something_to_do(case):
    """Every bot of this team has run since before it was installed."""
    case.claude.write_text("#!/bin/sh\n# newer\n")
    assert _bots(case) == f"{case.team}/{case.bots[0]} started before {case.link} last changed."


def test_the_claude_code_that_a_bot_names_itself_is_the_one_looked_at(case, tmp_path):
    own, bot = tmp_path / "own-claude", case.bots[0]
    own.write_text("#!/bin/sh\n")
    own.chmod(0o755)
    _env_files(case, bot)["bot"].write_text(f"CLAUDE_BIN={own}\n")
    for one in case.bots:
        _started(case, one)
    assert _bots(case) is None
    own.write_text("#!/bin/sh\n# newer\n")
    assert _bots(case) == f"{case.team}/{bot} started before {own} last changed."


def test_a_file_changed_when_it_or_a_link_on_the_way_to_it_did(tmp_path):
    old, new = tmp_path / "1", tmp_path / "2"
    for version in (old, new):
        version.mkdir()
        (version / "program").write_text("made up")
    current, link = tmp_path / "current", tmp_path / "link"
    current.symlink_to("1")
    link.symlink_to(current / "program")
    changed = nothing_to_do._last_change

    def later(change):
        before = changed(link)
        sleep(0.02)
        change()
        return changed(link) > before
    assert not later(lambda: None)
    assert later(lambda: (old / "program").write_text("another"))
    assert later(lambda: os.utime(old / "program", (1, 1))), "a copy that keeps its old time"

    def switched():
        current.unlink()
        current.symlink_to("2")
    assert later(switched), "a folder on the way leads elsewhere now"
    assert changed(tmp_path / "none") is None and changed(old / "program/none") is None


def test_the_later_of_a_files_two_times_counts(tmp_path):
    """The one it carries, which any program can set, and the one that the system keeps."""
    path, now = tmp_path / "file", time()
    path.write_text("made up")
    for carried in (now - 1_000, now + 1_000):
        os.utime(path, (carried, carried))
        assert nothing_to_do._last_change(path) == pytest.approx(max(carried, now), abs=60)


def test_a_file_whose_times_cannot_be_read_is_no_missing_file(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.symlink_to(second)
    second.symlink_to(first)
    with pytest.raises(OSError):
        nothing_to_do._last_change(first)


def test_the_files_that_only_a_start_reads_are_all_looked_at(case, tmp_path, monkeypatch):
    """A file of `secret_files:`, the App's key, the token of the Telegram channel, a connector's own copy, and Claude
    Code itself."""
    found = directory.published_directory(case.root)
    context, bot = found.contexts[0], case.bots[0]
    paths, declared = context.paths, context.fleet.bots[bot]
    monkeypatch.setitem(declared.secret_files, "SOME_FILE", "secrets/one.json")
    _env_files(case, bot)["bot"].write_text(f"GITHUB_APP_PRIVATE_KEY_PATH={tmp_path}/app.pem\n")
    monkeypatch.setattr(nothing_to_do, "telegram_handle", lambda _bot: "made_up_bot")
    monkeypatch.setattr(nothing_to_do, "_channel_file", lambda _bot: tmp_path / "channel.env")
    copy = case.root / "state/mcp/npm/@made-up/server@1.2.3"
    other = case.root / "state/mcp/npm/other@9.9.9"
    for one in (copy, other):
        one.mkdir(parents=True)
    settings = case.folder(bot) / ".mcp.json"
    settings.write_text(json.dumps({"mcpServers": {"x": {"args": ["npx", "-y", "@made-up/server@1.2.3"]}}}))
    read = nothing_to_do._read_at_start(found, context, bot)
    assert {paths.fleet_config_dir / "secrets/one.json", tmp_path / "app.pem", tmp_path / "channel.env", copy,
            case.link, _env_files(case, bot)["bot"]} <= set(read)
    assert other not in read


# What the comparison costs

@pytest.mark.parametrize("bots", [3, 20])
def test_how_long_the_files_take_to_compare(case, record_property, bots):
    """Every `apply` that finds no newer version pays this. The time goes into GitHub's report."""
    snapshot = _config(case)
    path = Path(snapshot["fleets"][case.team]["manifest"])
    team = yaml.safe_load(path.read_text())
    named = team["fleet"]["bots"]
    one = named["engineer"]
    named.update({f"engineer{number}": one for number in range(bots - len(named))})
    began = perf_counter()
    built = _render(_package(case), snapshot, path, path.read_bytes(), yaml.safe_dump(team, sort_keys=False).encode())
    record_property(f"comparing_the_files_of_{bots}_bots_s", round(perf_counter() - began, 3))
    assert len(built.effects["bot_paths"]) == bots
