"""A change of a team's settings restarts only the bots that it reaches, and the others keep running (claudlobby/stays_up.py).

The computer is tests/test_team_settings.py's: the real card, the real render and the updater's own stages, over a table that
stands in for the service manager. ``up`` adds what a look at a running bot needs: its session and when it last started.
"""
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import config_staging, directory, env_tiers, git_update as updater
from claudlobby.standalone import installation as stable
from claudlobby import nothing_to_do, planned_restart, stays_up, update_operation as operation
from claudlobby.config_install import bots_reached
from claudlobby.git_update import UpdateError, UpdateStore, read_update
from claudlobby.standalone.installation import InstallationError, RuntimeInUse
from claudlobby.plane.ids import mint_msg_id, mint_uid
from tests.test_add_team_or_bot import KILLS, _Killed, _second
from tests.test_config_staging import staging_case  # noqa: F401
from tests.test_team_projects import _project, running  # noqa: F401
from tests.test_team_settings import ENGINEER, TEXT, native_job, press  # noqa: F401
from tests.test_update_addition import _start

_REAL_LEVELS, _REAL_CHECK = env_tiers.read_tiers, updater._authorize_retained_operator
BOTS = ("engineer", "lead", "reviewer")
STOPS, STARTS = {"svc_activation_pause"}, {"svc_activation_start", "svc_activation_resume"}


def _unit(bot):
    return f"com.claudlobby.web-app.{bot}.service"


def can_look(case, root, monkeypatch, tmp_path, sessions):  # noqa: F811
    """What a look at a running bot needs on this computer: ``sessions`` says how one is seen. Gives the program that they run."""
    resolve = directory.resolve_paths
    monkeypatch.setattr(directory, "resolve_paths", lambda **asked: resolve(**{**asked, "package": case.native.package}))
    monkeypatch.setattr(directory, "is_generated_caller", lambda: False)
    monkeypatch.setattr(env_tiers, "read_tiers", _REAL_LEVELS)
    monkeypatch.setattr(nothing_to_do, "_START_S", 0)
    monkeypatch.setattr(nothing_to_do, "observe_sessions", lambda found, _deadline: {
        (context.fleet.name, bot): (sessions.get(bot, "ready"), lambda: None)
        for context in found.contexts for bot in context.fleet.bots})
    link, claude = root / "state/bin/claude", tmp_path / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(claude)
    nothing_to_do._claude.cache_clear()
    return claude


@pytest.fixture
def up(press, monkeypatch, tmp_path):  # noqa: F811
    """``press`` with bots that can be looked at. Each started after everything it reads; ``up.sessions`` says how one is seen."""
    case, answer = press.computer.case, press.computer.case.native.call
    press.root, press.sessions = press.computer.root, {}
    press.claude = can_look(case, press.root, monkeypatch, tmp_path, press.sessions)
    press.home = lambda bot: press.root / "local/web-app/runtime/bots" / bot
    press.key = press.root / "local/web-app/.env"  # one that every bot of the team starts with
    press.key.write_text("SHOP=1\n")

    def started(bot):
        time.sleep(0.02)  # the times of a file move in small steps
        (press.home(bot) / ".tmux-env").write_text("made up\n")

    def call(function, *args, **how):
        answered = answer(function, *args, **how)
        if function in STARTS:
            for bot in BOTS:
                if _unit(bot) in args and case.native.states[_unit(bot)].endswith(" active"):
                    started(bot)
        return answered
    monkeypatch.setattr(case.native, "call", call)
    press.started = started
    press.done = lambda which: {bot for bot in BOTS for function, args in case.native.calls
                                if function in which and _unit(bot) in args}
    for bot in BOTS:
        started(bot)
    case.native.calls.clear()
    return press


def _files(press, bot):
    """Every file in a bot's folder with its bytes and its place on the disk: one written anew has another."""
    return {path.relative_to(press.home(bot)): (path.lstat().st_ino, path.lstat().st_mtime_ns, path.read_bytes())
            for path in sorted(press.home(bot).rglob("*")) if path.is_file() and not path.is_symlink()}


def _named(press):
    return {row["bot"] for row in press.channel.scopes[-1]["bots"]}


def _behind(press):
    return {bot.rpartition("/")[2] for bot, _why in nothing_to_do.behind(directory.published_directory(press.root))}


@pytest.fixture
def told(monkeypatch):
    """What the leads hear, by the event."""
    heard = []
    monkeypatch.setattr(operation, "_notify_lead", lambda context, package, notice, request_id, event="team_restarted": (
        heard.append((context.fleet.name, event.partition("_")[0], notice))))
    return heard


@pytest.mark.parametrize("target,wanted,restarts", [
    (ENGINEER, {"mission": TEXT}, {"engineer"}),
    (ENGINEER, {"voice": "deadpan-wit"}, {"engineer"}),
    (ENGINEER, {"name": "Zo\u00eb"}, set(BOTS)),  # everybody's instructions say who is on the team
    (ENGINEER, {"model": "haiku"}, {"engineer", "lead"}),  # the lead's own instructions name every bot's model
    ("team", {"mission": TEXT}, set(BOTS))])
def test_only_the_bots_that_a_change_reaches_restart(up, told, target, wanted, restarts):
    was = {bot: _files(up, bot) for bot in BOTS}
    assert _behind(up) == set()
    up(wanted, target)
    record = read_update(up.installation)
    assert _named(up) == restarts and set(record["mission_edit"]["restarts"]) == {f"web-app/{bot}" for bot in restarts}
    assert {name.rpartition("/")[2] for name in updater.left_running(record)} == set(BOTS) - restarts
    assert ("stays" in record) is (restarts != set(BOTS))

    done = up.computer.case.run_job()
    assert (done["phase"], done["health_errors"]) == ("done", {}) and up.told()["settings_change"]["state"] == "done"
    assert up.done(STOPS) == up.done(STARTS) == restarts
    assert all(up.computer.case.native.states[_unit(bot)].endswith(" active") for bot in BOTS)
    for bot in BOTS:
        assert (_files(up, bot) == was[bot]) is (bot not in restarts)
    # Nobody works on with something old, and the computer's own record of its files holds.
    assert _behind(up) == set() and nothing_to_do.something_to_do(up.root) is None
    who, back = {0: ("", ""), 1: ("Engineer", "is"), 2: ("You and engineer", "are"), 3: ("Your team", "is")}[len(restarts)]
    words = f"{who} restarted for a change of a team and {back} back. Carry on with your work."
    assert told == ([("web-app", "team", words)] if restarts else [])


def test_a_team_s_mission_leaves_the_other_teams_running(up, told):
    case = up.computer.case
    _start(case, _second(case))
    assert case.run_job()["phase"] == "done"
    for bot in BOTS:
        (up.root / "local/docs-site/runtime/bots" / bot / ".tmux-env").write_text("made up\n")
    case.native.calls.clear()
    told.clear()
    up(TEXT)
    # The team that stays up sent a message. Without a request receipt its delivery cannot be confirmed.
    planned_restart.hold(up.root, {"request_id": str(uuid4()), "message_id": mint_msg_id(),
                                   "fleet_uid": mint_uid("fleet"), "selected_fleet": "docs-site",
                                   "recipient": "bot:web-app/lead", "body": "test message"})
    assert {(row["fleet"], row["bot"]) for row in up.channel.scopes[0]["bots"]} == {("web-app", bot) for bot in BOTS}
    assert set(updater.left_running(read_update(up.installation))) == {f"docs-site/{bot}" for bot in BOTS}
    assert case.run_job()["phase"] == "done" and up.done(STOPS) == up.done(STARTS) == set(BOTS)
    assert not [args for function, args in case.native.calls
                if function in STOPS | STARTS and any(f"com.claudlobby.docs-site.{bot}.service" in args for bot in BOTS)]
    assert told == [
        ("docs-site", "team", "1 message sent during the restart could not be confirmed; ask the teammate before sending "
                              "again. Carry on with your work."),
        ("web-app", "team", "Your team restarted for a change of a team and is back. Carry on with your work.")]


def test_another_kind_of_change_restarts_everybody(up):
    _project(up.computer, "new_project", "notes")
    assert "stays" not in read_update(up.installation) and "restarts" not in read_update(up.installation)["mission_edit"]
    assert up.computer.case.run_job()["phase"] == "done" and up.done(STOPS) == set(BOTS)


def _session(press):
    press.sessions["reviewer"] = "unknown"


def _own_settings(press):
    (press.home("reviewer") / ".claude/settings.json").write_text("{}\n")


@pytest.mark.parametrize("what,restarts", [
    (lambda press: press.key.write_text("SHOP=2\n"), set(BOTS)),
    (lambda press: press.claude.write_text("#!/bin/sh\n# newer\n"), set(BOTS)),
    (lambda press: (press.home("reviewer") / ".tmux-env").unlink(), {"engineer", "reviewer"}),
    (_session, {"engineer", "reviewer"}), (_own_settings, {"engineer", "reviewer"})],
    ids=["a key", "a newer Claude Code", "no start known", "a session that can't be seen", "its settings"])
def test_a_bot_that_runs_with_something_old_restarts_too(up, what, restarts):
    """What it reads only when it starts changed since: an update for nothing else would restart it as well."""
    what(up)
    up(TEXT, ENGINEER)
    assert _named(up) == restarts and up.computer.case.run_job()["phase"] == "done"
    assert up.done(STOPS) == restarts


def test_when_nothing_can_be_told_everybody_restarts(up, monkeypatch):
    monkeypatch.setattr(stays_up, "published_directory", lambda _root: 1 / 0)
    up(TEXT, ENGINEER)
    assert _named(up) == set(BOTS) and "stays" not in read_update(up.installation)


@pytest.fixture
def engineer_stopped(up, monkeypatch):
    from claudlobby.plane import team_running
    looked = team_running._looked_at
    monkeypatch.setattr(team_running, "_looked_at", lambda *args: [
        replace(bot, state="stopped") if bot.name == "engineer" else bot for bot in looked(*args)])


def test_a_stopped_bot_is_not_on_the_card_and_stays_stopped(up, engineer_stopped):
    native = up.computer.case.native
    native.states[_unit("engineer")] = "enabled loaded inactive"
    up(TEXT, ENGINEER)
    assert _named(up) == set() and read_update(up.installation)["mission_edit"]["restarts"] == []
    assert up.computer.case.run_job()["phase"] == "done"
    assert up.done(STOPS | STARTS) <= {"engineer"} and native.states[_unit("engineer")].endswith(" inactive")
    assert TEXT in (up.home("engineer") / "CLAUDE.md").read_text()


def test_a_stopped_bot_that_somebody_starts_meanwhile_does_not_restart(up, engineer_stopped):
    """The card didn't name it. For the service manager it runs."""
    up.refuses("preview_lapsed", TEXT, ENGINEER, cards=1)
    assert _named(up) == set() == up.done(STOPS) and TEXT not in up.file.read_text()


def test_one_changed_file_is_enough(staging_case):  # noqa: F811
    """Each file of a bot, its service and its list of Telegram people, which is not in its folder."""
    case = staging_case
    plan = config_staging.render_git_configuration([case.paths], revision=case.package.source_revision)
    same = [replace(change, after=change.before["node"]) for change in plan.changes]
    homes = plan.effects["bot_paths"]
    assert bots_reached(SimpleNamespace(changes=same, effects=plan.effects)) == set()
    reached = {}
    for index, change in enumerate(plan.changes):
        one = [*same[:index], replace(change, after={"kind": "file", "sha256": "0" * 64, "mode": 0o600}), *same[index + 1:]]
        for changes in (one, {item.target: item for item in one}):  # as it is published, and still in memory
            bots = bots_reached(SimpleNamespace(changes=changes, effects=plan.effects))
            assert bots == {bot for bot, paths in homes.items() if any(Path(change.target).is_relative_to(path) for path in paths)}
        reached.setdefault(next(iter(bots), None), set()).add(Path(change.target).name)
    assert {"access.json", "bot.conf", "CLAUDE.md", "skills", "tools", ".mcp.json", "settings.local.json",
            "com.primary.primary-worker.service"} <= reached["primary/primary-worker"]
    assert "access.json" not in reached["primary/primary-manager"] and "composed.json" in reached[None]


def _writes_its_settings(up):
    """What Claude Code does when a person tells a bot to allow something from now on."""
    path = up.home("reviewer") / ".claude/settings.local.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "model": "opus"}))
    return path, path.read_bytes()


def test_a_bot_that_keeps_running_may_write_its_own_settings_meanwhile(up, monkeypatch):
    wrote, stage = [], updater._application_stage

    def then(store, name, *args, **how):
        answered = stage(store, name, *args, **how)
        if name == "quiesce" and not wrote:
            wrote.append(_writes_its_settings(up))
        return answered
    up(TEXT, ENGINEER)
    monkeypatch.setattr(updater, "_application_stage", then)
    assert up.computer.case.run_job()["phase"] == "done"
    ((path, content),) = wrote
    assert path.read_bytes() == content and up.done(STOPS) == {"engineer"}
    assert _behind(up) == {"reviewer"}  # it started before that, so the next update restarts it


def test_a_publication_never_reaches_a_bot_that_keeps_running(up, monkeypatch):
    """The check before the first stop says so already. This is the last one, at the files."""
    from claudlobby import config_install
    up(TEXT, ENGINEER)
    record = read_update(up.installation)
    plan = operation.read_rendered(up.root, record["config_fingerprint"])
    kept = {change.target for change in config_install._published_here(plan, record)}
    homes = [str(up.home(bot)) for bot in ("lead", "reviewer")]
    assert {change.target for change in plan.changes} - kept == {
        change.target for change in plan.changes if change.target.startswith(tuple(homes))} != set()
    everybody = {**record, "stays": {**record["stays"], "x": {"intent": {"declaration": {"fleet": "web-app", "bot": "engineer"}}}}}
    with pytest.raises(config_install.ConfigInstallError, match="would change a bot that keeps running: web-app/engineer"):
        config_install._published_here(plan, everybody)


@pytest.mark.parametrize("when", ["on the card", "after the yes"])
def test_a_bot_that_the_card_did_not_name_never_restarts(up, monkeypatch, when):
    newer = lambda *_: up.key.write_text("SHOP=2\n")  # noqa: E731
    if when == "on the card":
        up.refuses("preview_lapsed", TEXT, ENGINEER, cards=1, during=newer)
    else:
        adapter = operation._left_running

        def meanwhile(*args, **how):
            newer()
            return adapter(*args, **how)
        monkeypatch.setattr(operation, "_left_running", meanwhile)
        up.refuses("preview_lapsed", TEXT, ENGINEER, cards=1)
    assert up.done(STOPS) == set() and TEXT not in up.file.read_text()
    assert up.told()["settings_change"]["state"] == "refused" and read_update(up.installation)["finalized"] is False


@pytest.mark.parametrize("killed", KILLS)
def test_a_change_cut_off_at_any_step_goes_on_and_leaves_the_others_running(up, monkeypatch, killed):
    was = {bot: _files(up, bot) for bot in ("lead", "reviewer")}
    asked = up(TEXT, ENGINEER)["request_id"]
    with monkeypatch.context() as patch:
        KILLS[killed](patch, up.computer.case)
        with pytest.raises(_Killed):
            up.computer.case.run_job()
    if read_update(up.installation)["phase"] != "done":
        updater.apply_or_continue(up.installation, expected_request_id=asked)
    if read_update(up.installation)["phase"] != "done":
        up.computer.case.run_job()
    done = read_update(up.installation)
    assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {})
    assert up.done(STOPS | STARTS) == {"engineer"} and {bot: _files(up, bot) for bot in was} == was
    assert all(up.computer.case.native.states[_unit(bot)].endswith(" active") for bot in BOTS)
    assert TEXT in (up.home("engineer") / "CLAUDE.md").read_text()


def test_a_bot_that_a_person_stops_meanwhile_stays_stopped(up, monkeypatch):
    stage, native = updater._application_stage, up.computer.case.native

    def then(store, name, *args, **how):
        answered = stage(store, name, *args, **how)
        if name == "quiesce":
            native.states[_unit("reviewer")] = "enabled loaded inactive"
        return answered
    up(TEXT, ENGINEER)
    monkeypatch.setattr(updater, "_application_stage", then)
    assert up.computer.case.run_job()["phase"] == "done" and up.done(STARTS) == {"engineer"}
    assert native.states[_unit("reviewer")].endswith(" inactive")


# The commands of the bots that keep running

def test_a_long_command_ends_the_change_before_anybody_stops(up, monkeypatch):
    monkeypatch.setattr(operation, "_COMMANDS_S", 0.2)
    asked, before = up(TEXT, ENGINEER)["request_id"], up.file.read_bytes()
    # One that ran before the update began is waited for already. This one begins while the update looks at the bots.
    command = []
    with native_job(monkeypatch) as patch, pytest.raises(UpdateError, match="needs a moment without any claudlobby command"):
        patch.setattr(operation, "_wait_for_all", lambda *_: command.append(stable._runtime_lock(up.installation)))
        updater._run_native_update(up.installation)
    os.close(*command)
    assert up.done(STOPS) == set() and up.file.read_bytes() == before
    assert up.told()["settings_change"] == {
        "request_id": asked, "target": ENGINEER, "set": {"mission": TEXT}, "state": "refused", "busy": []}
    up(TEXT, ENGINEER)
    assert up.computer.case.run_job()["phase"] == "done" and up.done(STOPS) == {"engineer"}


@pytest.mark.parametrize("command", [False, True])
def test_after_a_wait_for_a_command_the_files_are_looked_at_again(up, monkeypatch, command):
    up(TEXT, ENGINEER)
    looks = []
    monkeypatch.setattr(operation, "_wait_for_all", lambda *_: False)
    monkeypatch.setattr(operation, "_refuse_a_change", lambda *_: looks.append(time.monotonic()))
    if command:
        fd = stable._runtime_lock(up.installation)
        threading.Timer(0.2, lambda: os.close(fd)).start()
    with UpdateStore(up.installation) as store:
        operation._settle(store, None)
    assert len(looks) == 1 + command and looks[-1] - looks[0] >= 0.1 * command


def test_an_update_that_leaves_nobody_running_does_not_look_for_that_moment(up, monkeypatch):
    monkeypatch.setattr(operation, "_wait_for_commands", lambda *_: pytest.fail("looked"))
    up(TEXT)
    assert up.computer.case.run_job()["phase"] == "done"


@pytest.fixture
def swap(up):
    """A change at the point where it puts its files in place: ``begin()`` holds the commands back until ``end()``."""
    held = []

    def begin(runs=True, maintenance=False, target=ENGINEER):
        up(TEXT, target)
        if maintenance:
            path = up.root / "state/update.json"
            before, beside = path.read_bytes(), path.with_name("beside.json")

            def put(content):  # in one step, as the updater does: a command may read it at any moment
                beside.write_bytes(content)
                os.replace(beside, path)
            put(json.dumps({**json.loads(before), "maintenance": True}).encode())
            held.append(lambda: put(before))
        else:
            fd = stable._runtime_lock(up.installation, exclusive=True)
            held.append(lambda: os.close(fd))
        if runs:
            store = UpdateStore(up.installation).__enter__()
            # The worker saves the end of maintenance before releasing its process lock.
            held.insert(0, lambda: store.__exit__(None, None, None))

    def end():
        while held:
            held.pop()()
    yield SimpleNamespace(begin=begin, end=end, installation=up.installation)
    end()


@pytest.mark.parametrize("maintenance", [False, True])
def test_a_command_waits_while_a_change_puts_its_files_in_place(swap, maintenance):
    swap.begin(maintenance=maintenance)
    began = time.monotonic()
    threading.Timer(0.3, swap.end).start()
    os.close(stable._command_lock(swap.installation))
    assert 0.2 < time.monotonic() - began < 20


@pytest.mark.parametrize("maintenance", [False, True])
def test_a_command_can_enter_if_the_update_finished_between_checks(swap, monkeypatch, maintenance):
    swap.begin(maintenance=maintenance)
    probe = stable._swap_under_way
    finished = []

    def finish(installation):
        swap.end()
        finished.append(True)
        return probe(installation)

    monkeypatch.setattr(stable, "_swap_under_way", finish)
    os.close(stable._command_lock(swap.installation))
    assert finished == [True]


def test_a_command_still_refuses_maintenance_without_a_worker(swap):
    swap.begin(runs=False, maintenance=True)
    with pytest.raises(RuntimeInUse, match="maintenance is active"):
        stable._command_lock(swap.installation)


@pytest.mark.parametrize("why", ["it lasts", "the updater is gone", "every bot stops", "it has the lock of its caller"])
def test_a_command_that_can_not_wait_is_refused_with_the_words_of_before(swap, monkeypatch, why):
    monkeypatch.setattr(stable, "_SWAP_WAIT_S", 0.2 if why == "it lasts" else 60)
    inherited = stable._runtime_lock(swap.installation) if why == "it has the lock of its caller" else None
    if inherited is None:
        swap.begin(runs=why != "the updater is gone", target="team" if why == "every bot stops" else ENGINEER)
    else:
        monkeypatch.setattr(stable, "_check_maintenance", lambda _installation: (_ for _ in ()).throw(
            RuntimeInUse("maintenance is active; use host update status or recovery")))
    began = time.monotonic()
    with pytest.raises(InstallationError, match="runtime is in use|maintenance is active"):
        stable._command_lock(swap.installation, inherited)
    assert time.monotonic() - began < 5
    if inherited is not None:
        os.close(inherited)


def test_somebody_who_looks_whether_an_update_runs_keeps_none_from_beginning(up):
    up(TEXT, ENGINEER)
    lock = up.root / "state/update.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    assert stable._swap_under_way(up.installation) is False
    fcntl.flock(fd, fcntl.LOCK_SH)
    threading.Timer(0.03, lambda: fcntl.flock(fd, fcntl.LOCK_UN)).start()
    with UpdateStore(up.installation):
        assert stable._swap_under_way(up.installation) is True
        with pytest.raises(UpdateError, match="lock"), UpdateStore(up.installation):
            pass
    os.close(fd)


# The record and its words

@pytest.mark.parametrize("change", ["ok", "empty", "restarts too", "no approval", "in the scope", "another name"])
def test_a_record_that_leaves_bots_running_is_checked(up, change):
    up(TEXT, ENGINEER)
    record = read_update(up.installation)
    stays, edit = record["stays"], record["mission_edit"]
    first = sorted(stays)[0]
    if change == "empty":
        record["stays"] = {}
    elif change == "restarts too":
        edit["restarts"] = sorted(["web-app/engineer", "web-app/lead"])
    elif change == "no approval":
        del edit["restarts"]
    elif change == "in the scope":
        record["scope"] = sorted([*record["scope"], first])
    elif change == "another name":
        stays["other.service"] = stays.pop(first)
    if change == "ok":
        updater._validate(up.installation, record)
        return
    with pytest.raises(UpdateError):
        updater._validate(up.installation, record)


@pytest.mark.parametrize("restarts,fine", [
    ([], True), (["a/b", "a/c"], True), (["a/c", "a/b"], False), (["a/b", "a/b"], False), (["b"], False), ("a/b", False),
    ([1], False), (["a/b/c"], False), (["a/ b"], False), (None, False)])
def test_what_an_approval_may_name(restarts, fine):
    assert updater._valid_restarts(restarts) is fine


def test_an_unfinished_change_names_its_bots(up):
    up({"model": "haiku"}, ENGINEER)
    record = read_update(up.installation)
    rows = {row["intent"]["declaration"]["bot"]: row for row in record["consumers"].values() if row["intent"]["bot_binding"]}
    assert set(rows) == {"engineer", "lead"}
    rows["engineer"]["stop"] = "done"
    assert updater._bots_down(record) == "web-app/engineer is stopped"
    rows["lead"]["stop"] = "done"
    assert updater._bots_down(record) == "web-app/engineer and web-app/lead are stopped"
    rows["engineer"]["restore"] = "pending"
    assert updater._bots_down(record) == "web-app/lead is stopped"
    assert updater._bots_told_to_start(record) == (
        "web-app/engineer was told to start, and nobody has looked yet whether it runs")


def test_what_a_lead_reads_when_only_some_of_its_team_restart():
    warned = lambda bots: planned_restart.lead_warning(reason="team change", bots=bots, lead="kay")  # noqa: E731
    began = "A change of a team"
    assert warned(["ivo"]) == (f"{began} is about to restart ivo. The rest of your team keeps running. Give ivo no new work "
                               "until it is back, and tell a busy one to finish its step and commit.")
    assert warned(["kay"]) == (f"{began} is about to restart you. The rest of your team keeps running. Finish the step you "
                               "are in, commit and start nothing new.")
    assert warned(["ivo", "kay", "max"]) == (
        f"{began} is about to restart you, ivo and max. The rest of your team keeps running. Finish the step you are in, "
        "commit and start nothing new. Give ivo and max no new work until they are back, and tell a busy one to finish its "
        "step and commit.")
    after = lambda bots, **more: planned_restart.lead_notice(0, 0, reason="team change", bots=bots, lead="kay", **more)  # noqa: E731
    why, on = "restarted for a change of a team", "Carry on with your work."
    assert planned_restart.lead_notice(0, 0, reason="team change") == f"Your team {why} and is back. {on}"
    assert after(["ivo"]) == f"Ivo {why} and is back. {on}" and after(["kay"]) == f"You {why} and are back. {on}"
    assert after(["ivo", "kay"]) == f"You and ivo {why} and are back. {on}"
    down = {"down": "ivo did not come back."}
    assert after(["ivo"], **down).startswith(f"Ivo {why}. ivo did not come back. The rest of the team is running.")
    assert after(None, **down).startswith(f"Your team {why}. ivo did not come back. The rest of the team is back.")


def test_no_bot_that_keeps_running_can_carry_an_update_on(up, monkeypatch):
    """The check before each step of an update asks the service manager whether one of the bots is behind the call."""
    up(TEXT, ENGINEER)
    record, asked = read_update(up.installation), []

    def call(_function, _path, target, *_rest, **_how):
        asked.append(target)
        return SimpleNamespace(returncode=int(target == _unit("reviewer")), stdout="")
    for name in ("BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(UpdateError, match="operator ancestry is managed"):
        _REAL_CHECK(SimpleNamespace(load=lambda: record), SimpleNamespace(call=call))
    assert _unit("reviewer") in asked and _unit("reviewer") in record["stays"]
