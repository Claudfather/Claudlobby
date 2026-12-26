"""`host update apply` without a commit, when an update would change nothing: no bot is stopped.

The look is the real one: the real render of the published team, and the real files of its bots. Only the sessions
are stand-ins, since no bot runs here.
"""

import json
import os
import subprocess
from pathlib import Path
from time import perf_counter

import pytest

from claudlobby import directory, git_update as updater, nothing_to_do, update_entry
from claudlobby.git_update import read_update
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_add_team_or_bot import _config, _in_use, _second
from tests.test_team_add import _package

LOOK_S = 1_000  # how long before "now" the bots of these tests started


@pytest.fixture
def case(tmp_path, monkeypatch):
    """A computer whose one team runs what was published last. `sessions` says how each bot is seen."""
    case = _in_use(tmp_path, monkeypatch)
    package = _package(case)
    resolve = directory.resolve_paths
    monkeypatch.setattr(directory, "resolve_paths", lambda **asked: resolve(**{**asked, "package": package}))
    monkeypatch.setattr(directory, "is_generated_caller", lambda: False)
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
    case.bots = sorted(directory.published_directory(case.root).contexts[0].fleet.bots)
    case.folder = lambda bot: case.root / "runtime" / case.team / bot
    for bot in case.bots:
        _started(case, bot)
    return case


def _started(case, bot, ago=-LOOK_S):
    """The bot's last start, by default after every file here was written."""
    stamp = case.folder(bot) / "data/.spawn"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("boot\n")
    now = stamp.stat().st_mtime
    os.utime(stamp, (now - ago, now - ago))


def _look(case):
    return nothing_to_do.something_to_do(case.root)


def _apply(case, target=None):
    return updater.apply_or_continue(case.installation, target=target, from_prepared_remote=True)


@pytest.fixture
def newest(case, monkeypatch):
    """The source has no newer version, and the installed application answers in this process."""
    case.newest = updater._head(case.installation)
    monkeypatch.setattr(updater, "_fetch_prepared_target", lambda _installation, asked: asked or case.newest)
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
    assert "So the update goes on." not in capsys.readouterr().err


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

    def run_path(path, **options):
        found = real(path, **options)
        return {**found, "read_installation": lambda _directory: case.installation}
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


@pytest.mark.parametrize("answer", ["no answer", "refused", "not JSON", "a number"])
def test_a_look_that_fails_holds_no_update_back(newest, monkeypatch, capsys, answer):
    run = updater.subprocess.run

    def fails(command, *args, **options):
        if command[-1:] != ["something-to-do"]:
            return run(command, *args, **options)
        if answer == "no answer":
            raise subprocess.TimeoutExpired(command, options["timeout"])
        if answer == "refused":
            raise subprocess.CalledProcessError(6, command, stderr="the reason\n")
        return subprocess.CompletedProcess(command, 0, "7" if answer == "a number" else "what?", "")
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


def test_the_installed_application_answers_the_updater(case, monkeypatch, capsys):
    monkeypatch.setattr(update_entry, "read_installation", lambda _directory: case.installation)
    assert update_entry.main([str(case.installation.directory), "something-to-do"]) == 0
    assert json.loads(capsys.readouterr().out) is None


# What counts as something to do: the files

def test_nothing_changed(case):
    assert _look(case) is None


def test_a_changed_team_file_is_something_to_do(case):
    path = Path(_config(case)["fleets"][case.team]["manifest"])
    path.write_text(path.read_text() + "# a note\n")
    assert _look(case) == f"The team {case.team} changed since the last update."


def test_a_team_file_that_nobody_added_is_something_to_do(case):
    for path, content in _second(case).items():
        Path(path).parent.mkdir(parents=True)
        Path(path).write_bytes(content)
    assert _look(case) == "The files on this computer changed since the last update."


@pytest.mark.parametrize("how", ["edited", "gone", "another mode"])
def test_a_generated_file_changed_by_hand_is_something_to_do(case, how):
    """The team files say the same as before, so only the disk shows it."""
    path = case.folder(case.bots[0]) / "CLAUDE.md"
    if how == "edited":
        path.write_text(path.read_text() + "by hand\n")
    elif how == "gone":
        path.unlink()
    else:
        path.chmod(path.stat().st_mode & 0o777 ^ 0o040)
    assert _look(case) == f"An update would write {path} anew."


def test_what_a_running_bot_writes_itself_is_nothing_to_do(case):
    """`composed.json` carries its time, and a Telegram bot writes its own `access.json`."""
    for row in _config(case)["owned_outputs"]:
        if Path(row["target"]).name in ("composed.json", "access.json"):
            Path(row["target"]).write_text("{}\n")
    assert _look(case) is None


# The bots: what one reads only when it starts

def _env_files(case, bot):
    return {"home": Path(os.environ["HOME"]) / ".env", "computer": case.root / ".env",
            "team": case.root / "local" / case.team / ".env", "bot": case.folder(bot) / ".env"}


@pytest.mark.parametrize("level", ["home", "computer", "team", "bot"])
def test_a_bot_that_started_before_an_env_file_changed_is_something_to_do(case, level):
    """The file's time says so. No key is read for it, and none is shown."""
    bot = case.bots[0]
    path = _env_files(case, bot)[level]
    path.write_text("SOME_KEY=made-up-value\n")
    assert _look(case) is None, "it started later"
    _started(case, bot, ago=LOOK_S)
    said = _look(case)
    assert said == f"{case.team}/{bot} started before {path} last changed."


def test_a_file_that_kept_its_old_time_still_counts(case):
    """A copy put back with `cp -p` or `touch -d` has an old time of its own, but the change is new."""
    bot = case.bots[0]
    path = _env_files(case, bot)["bot"]
    path.write_text("SOME_KEY=made-up-value\n")
    os.utime(path, (1, 1))
    _started(case, bot, ago=LOOK_S)
    assert f"started before {path} last changed." in _look(case)


def test_a_change_just_before_the_start_counts_as_after_it(case):
    """The stamp is written a moment after the session read its files."""
    bot = case.bots[0]
    path = _env_files(case, bot)["bot"]
    path.write_text("SOME_KEY=made-up-value\n")
    _started(case, bot, ago=-nothing_to_do._START_S / 2)
    assert f"started before {path} last changed." in _look(case)


def test_a_bot_that_does_not_run_has_nothing_old(case):
    path = _env_files(case, case.bots[0])["bot"]
    path.write_text("SOME_KEY=made-up-value\n")
    _started(case, case.bots[0], ago=LOOK_S)
    case.sessions[case.bots[0]] = "absent"
    assert _look(case) is None


@pytest.mark.parametrize("unseen", ["its session", "its start"])
def test_a_bot_that_cannot_be_seen_is_something_to_do(case, unseen):
    bot = case.bots[-1]
    if unseen == "its session":
        case.sessions[bot] = "unknown"
    else:
        (case.folder(bot) / "data/.spawn").unlink()
    assert _look(case) == f"{case.team}/{bot} could not be looked at."


def test_a_bot_left_running_over_an_earlier_change_is_something_to_do(case, monkeypatch):
    """The file is as it was published, and the bot started before that."""
    bot = case.bots[0]
    monkeypatch.setattr(nothing_to_do, "_read_at_start", lambda *_: [])
    path = case.folder(bot) / "CLAUDE.md"
    os.utime(path)
    _started(case, bot, ago=LOOK_S)
    assert f"{case.team}/{bot} started before {case.folder(bot)}/" in _look(case)


def test_a_newer_claude_code_is_something_to_do(case):
    """Every bot of this team has run since before it was installed."""
    for bot in case.bots:
        _started(case, bot, ago=LOOK_S)
    assert _look(case) == f"{case.team}/{case.bots[0]} started before {case.link} last changed."


def test_a_link_counts_as_changed_when_what_it_leads_to_did(tmp_path):
    program, second, first = tmp_path / "program", tmp_path / "current", tmp_path / "link"
    program.write_text("1")
    second.symlink_to(program)
    first.symlink_to(second)
    before = nothing_to_do._last_change(first)
    while program.stat().st_ctime <= before:
        program.write_text("2")
    assert nothing_to_do._last_change(first) == program.stat().st_ctime > before
    assert nothing_to_do._last_change(tmp_path / "none") is None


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


def test_a_missing_claude_code_is_said_to_be_unseen(case, monkeypatch):
    monkeypatch.setattr(nothing_to_do, "_claude", lambda *_: None)
    assert _look(case) == f"{case.team}/{case.bots[0]} could not be looked at."


# What the comparison costs

@pytest.mark.parametrize("bots", [2, 20])
def test_how_long_the_files_take_to_compare(case, monkeypatch, record_property, bots):
    """Every `apply` that finds no newer version pays this. The time goes into GitHub's report."""
    import yaml
    path = Path(_config(case)["fleets"][case.team]["manifest"])
    body = yaml.safe_load(path.read_text())
    one = body["fleet"]["bots"][-1] if isinstance(body["fleet"].get("bots"), list) else None
    if one is None:
        name, one = next(reversed(body["bots"].items()))
        body["bots"].update({f"{name}{number}": one for number in range(bots - len(body["bots"]))})
    else:
        body["fleet"]["bots"] += [{**one, "name": f"{one['name']}{number}"}
                                  for number in range(bots - len(body["fleet"]["bots"]))]
    snapshot = _config(case)
    content = yaml.safe_dump(body, sort_keys=False).encode()
    from claudlobby.projects_edit import _render
    began = perf_counter()
    built = _render(_package(case), snapshot, path, path.read_bytes(), content)
    took = perf_counter() - began
    record_property(f"comparing_the_files_of_{bots}_bots_s", round(took, 3))
    assert len(built.effects["bot_paths"]) == bots
