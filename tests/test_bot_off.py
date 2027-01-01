"""A bot leaves a stopped team, from the workspace: the file, what the others may do, the plan, the card and the change
(claudlobby/off_edit.py, claudlobby/plane/team_off.py), where its folder and its keys go (claudlobby/bot_left.py), the computer
run's off intent, and what the overview read tells of it.

The team is that of tests/test_team_bot.py: started by the computer run, with the updater's own stages and the real team file,
and then stopped. ``off(name)`` is the website's run that asks for one bot less.
"""
from dataclasses import replace
import json
from pathlib import Path
import re
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from claudlobby import bot_left, composer, config_install, git_projects, git_update, off_edit, projects_edit, stop_record
from claudlobby import update_operation as operation
from claudlobby.bot_edit import GROWN_JOBS, SETTINGS
from claudlobby.commands import host_owner_setup as guide
from claudlobby.commands.owner_setup_consent import StdioGuideConsent
from claudlobby.commands.owner_stdio import StdioRefused
from claudlobby.git_update import MissionConflict, apply_or_continue, read_update
from claudlobby.plane import sampler, team_answer, team_lead, team_off, team_start
from claudlobby.planned_restart import taking_off
from claudlobby.team_from_choices import Differs, without
from tests.test_add_team_or_bot import _after, _Killed, _publication, _second, _stage
from tests.test_stays_up import can_look
from tests.test_task_operations import estate  # noqa: F401
from tests.test_team_answer import ALIAS, permissions, tmp_path  # noqa: F401
from tests.test_team_bot import TEAM, _kept, _known, _rules, _units, joining
from tests.test_team_lead import _decide, _state, team  # noqa: F401
from tests.test_team_projects import Channel
from tests.test_team_run_choices import computer  # noqa: F401
from tests.test_team_settings import native_job
from tests.test_update_addition import _start


def leaving(computer, monkeypatch, **start):  # noqa: F811
    """The team of ``joining`` with every bot stopped, and ``off(name)``. ``off.stop(name)`` stops one that was started."""
    join = joining(computer, monkeypatch, **start)
    native, down = computer.case.native, set()

    def run(name="rhea", *, fleet=join.team, state=None, ssh=None, during=None, decline=False):
        run.channel = Channel(during=during, decline=decline)
        asked, consent = {"fleet": fleet, "bot": name}, StdioGuideConsent(run.channel)
        if state is not None or ssh is not None:
            return guide._off_run(computer.computer.paths(), computer.access, native.package, state or "started", asked,
                                  consent=consent, ssh=ssh).data
        return guide.run_computer(SimpleNamespace(update_record=None, take_off=asked), computer.computer.paths(),
                                  computer.access, consent=consent, profile=computer.computer.profile).data

    def refuses(code, *args, cards=0, **how):
        with pytest.raises(StdioRefused) as refused:
            run(*args, **how)
        assert (refused.value.code, len(run.channel.cards)) == (code, cards)
        return refused.value.data

    def stop(*names, fleet=join.team):
        """As ``bot stop`` leaves it: no service of it, and the stop on record."""
        for name in names:
            unit = f"com.claudlobby.{fleet}.{name}.service"
            native.states.pop(unit)
            (computer.case.directory / unit).unlink()
            stop_record.write_stop(computer.root / f"local/{fleet}/runtime/bots" / name, by="operator", reason=None,
                                   request_id="stopped")
            down.add((fleet, name))

    def ends(why):
        """The job from start to end, when it ends without the change."""
        with native_job(monkeypatch), pytest.raises(Exception, match=why):
            git_update._run_native_update(join.installation)

    monkeypatch.setattr(sampler, "look_once", lambda _root, panes: [
        {**pane, "status": "gone" if (pane["fleet"], pane["bot"]) in down else "up"} for pane in panes])
    run.refuses, run.stop, run.down, run.computer, run.native, run.ends = refuses, stop, down, computer, native, ends
    for name in ("team", "installation", "waits_in_vain", "file", "folder", "work", "told", "config"):
        setattr(run, name, getattr(join, name))
    run.join, run.left = join, computer.root / bot_left.FOLDER
    stop("dee", "zoe", "rhea")
    return run


@pytest.fixture
def off(computer, monkeypatch):  # noqa: F811
    return leaving(computer, monkeypatch)


def _finished(off, name, asked, *, others=("dee", "zoe")):
    """The change is through: the bot is nowhere but in its place, and the others are down as before."""
    done, prefix = read_update(off.installation), f"com.claudlobby.{off.team}"
    assert (done["request_id"], done["phase"], done["health_errors"]) == (asked, "done", {})
    config = off.config()
    assert list(yaml.safe_load(off.file.read_bytes())["fleet"]["bots"]) == list(others)
    assert set(config["identities"]["fleets"][off.team]["bots"]) == set(others)
    assert {(bot, system) for fleet, bot, system in _units(off) if fleet == off.team} == {
        (bot, system) for bot in others for system in ("Darwin", "Linux")}
    assert _known(off, name) is not None  # so its short name stays its own
    assert not (off.folder / name).exists() and not any(f"/{name}/" in row["target"] for row in config["owned_outputs"])
    assert not any(f"{prefix}.{bot}.service" in off.native.states for bot in (*others, name))
    assert all(stop_record.read_stop(off.folder / bot)["request_id"] == "stopped" for bot in others)
    change = off.told()["off_change"]
    assert (change["request_id"], change["bot"], change["state"], change["busy"]) == (asked, name, "done", [])
    # And the lead is still to be told, once.
    assert {path.name: path.read_text() for path in (off.computer.root / "state/answers-to-send" / off.team).iterdir()} == {
        f"left_{asked}": "dee\n"}


def test_a_bot_leaves_on_one_card(off):
    file, was, rules = off.file.read_bytes(), _kept(off), {name: _rules(off, name) for name in ("dee", "zoe", "rhea")}
    (off.folder / "rhea/data/notes.md").write_text("mine")
    inside = {path.relative_to(off.folder / "rhea"): path.lstat() for path in (off.folder / "rhea").rglob("*")}
    number = off.config()["identities"]["fleets"][TEAM]["bots"]["rhea"]
    assert (off.told()["takes_off"], off.told()["off_change"]) == ("yes", None)
    data = off()
    (card,) = off.channel.scopes
    assert off.channel.cards == ["take_off"] and card.keys() == {*team_off.CARD_KEYS, "names"}
    assert off.channel.long and off.channel.expiries == [card["expires_at"]]
    assert {key: card[key] for key in card.keys() - {"expires_at", "request_id"}} == {
        "fleet": TEAM, "lead": "dee",
        "bot": {"name": "rhea", "shown": "Rhea", "from": "cast.rhea", "own_job": False, "model": "sonnet", "voice": None,
                "does": "checks", "job": "Reviews each change and tries to break it."},
        "nobody_checks": True, "nobody_changes": False, "others": [], "open": 0, "projects": [], "keys": False,
        "taken_back": [], "taken_back_more": 0, "takes_back": False, "bots": [],
        "names": {"teams": {TEAM: "Online store"}, "bots": {f"{TEAM}/dee": "Dee", f"{TEAM}/rhea": "Rhea"}}}
    record = read_update(off.installation)
    assert data == {"state": "bot_leaving", "request_id": card["request_id"]} and record["request_id"] == card["request_id"]
    assert record["mission_edit"]["authority"].startswith("workspace-card:")

    # Until the updater has it nothing changed, and nothing else can begin.
    change = {"request_id": card["request_id"], "bot": "rhea", "name": "Rhea", "folder": None, "busy": []}
    assert off.told()["off_change"] == {**change, "state": "changing"} and off.file.read_bytes() == file
    assert (off.folder / "rhea/data/notes.md").read_text() == "mine" and not off.left.exists()
    off.refuses("busy", "zoe")
    with pytest.raises(StdioRefused, match="^busy$"):  # the page's own start of the team too
        guide._team_running_run(off.computer.computer.paths(), off.computer.access, off.native.package, "started",
                                {"fleet": TEAM, "do": "start"}, consent=StdioGuideConsent(Channel()), ssh=None)
    off.work()
    _finished(off, "rhea", card["request_id"])
    assert off.told()["off_change"] == {**change, "folder": True, "state": "done"} and off.told()["takes_off"] == "two_bots"
    assert off.file.read_bytes() == without(file, "rhea", off.native.package, Path.home() / "claudfather-projects")

    # Its folder stays as it was, file for file, in a place of its own.
    place = off.left / card["request_id"]
    assert sorted(path.name for path in place.iterdir()) == ["bot", "left.json"]
    there = {path.relative_to(place / "bot"): path.lstat() for path in (place / "bot").rglob("*")}
    assert there.keys() == inside.keys()
    assert all((there[name].st_ino, there[name].st_mode, there[name].st_mtime_ns) == (one.st_ino, one.st_mode, one.st_mtime_ns)
               for name, one in inside.items() if not stat.S_ISDIR(one.st_mode))
    assert stat.S_IMODE(off.left.stat().st_mode) == stat.S_IMODE(place.stat().st_mode) == 0o700
    note = json.loads((place / "left.json").read_text())
    assert {key: note[key] for key in ("fleet", "bot", "bot_uid", "shown", "folder")} == {
        "fleet": TEAM, "bot": "rhea", "bot_uid": number, "shown": "Rhea", "folder": str(off.folder / "rhea")}
    assert note["declared"] == yaml.safe_load(file)["fleet"]["bots"]["rhea"]
    assert "rhea" not in (off.computer.root / "runtime/_host/bot-handles").read_text()

    # The others: whom each is told of and what the lead may do. Nothing else of them changed.
    now = _kept(off)
    assert was.keys() - now.keys() == {key for key in was if key[0] == "rhea"} and now.keys() <= was.keys()
    assert {file for _, file in {key for key in now if was[key] != now[key]}} <= {"CLAUDE.md", SETTINGS}
    for name in ("dee", "zoe"):
        (allow, deny), (new_allow, new_deny) = rules[name], _rules(off, name)
        assert set(deny) - set(new_deny) == {f"Edit(/{off.folder}/rhea/**)", f"Read(/{off.folder}/rhea/**)"}
        assert set(new_deny) <= set(deny) and set(new_allow) <= set(allow)
        lost = set(allow) - set(new_allow)
        assert bool(lost) is (name == "dee") and all(" bot " in rule and " rhea" in rule for rule in lost)
        assert set(bot_left.left_rules(off.computer.root)) <= set(new_deny)
    # From two to one the lead would work alone: that is another change. Asked again for the one that left, it says so.
    off.refuses("two_bots", "zoe")
    off.refuses("no_bot", "rhea")


def _killed_outright(patch, case):
    """Before anything is stopped or moved. The process is gone, so nothing of its end is on record, and going on goes on.
    A run that an error ends writes that down, and closes the change (the test after this one)."""
    for last in ("_record_outcome", "_notify_unfinished", "_record_stopped_run", "_close_waited_out"):
        patch.setattr(git_update, last, lambda *_args, **_kwargs: None)
    _after(patch, operation, "_wait_for_commands")


KILLS = {
    "asked for": _killed_outright,
    "the folder is made": lambda patch, case: _after(patch, bot_left, "_place"),
    "the folder is moved": lambda patch, case: _after(patch, bot_left, "_move", when=lambda source, place, name: name == "bot"),
    "the keys are moved": lambda patch, case: _after(patch, bot_left, "_move", when=lambda source, place, name: name == "keys"),
    "all is moved": lambda patch, case: _after(patch, operation, "_set_aside"),
    "files published": _publication,
    "configuration committed": _stage("publish"),
    "ended with the bot": lambda patch, case: _after(patch, operation, "_end_with_the_bot"),
    "restored": _stage("restore"),
}


@pytest.mark.parametrize("killed", KILLS)
def test_a_job_cut_off_anywhere_ends_with_the_bot_off_the_team(off, monkeypatch, killed):
    case, keys = off.computer.case, bot_left.keys_of(off.computer.root, TEAM, "rhea")
    keys.mkdir(parents=True, mode=0o700)
    (keys / "shop.json").write_text("{}")
    asked = off()["request_id"]
    assert off.channel.scopes[0]["keys"] is True
    with monkeypatch.context() as patch:
        KILLS[killed](patch, case)
        with pytest.raises(_Killed):
            case.run_job()
    apply_or_continue(case.installation, expected_request_id=asked)
    if read_update(case.installation)["phase"] != "done":
        case.run_job()
    _finished(off, "rhea", asked)
    (place,) = off.left.iterdir()
    assert sorted(path.name for path in place.iterdir()) == ["bot", "keys", "left.json"]
    assert (place / "bot/CLAUDE.md").is_file() and (place / "keys/shop.json").read_text() == "{}" and not keys.exists()
    assert off.told()["off_change"]["folder"] is True


def test_a_run_that_an_error_ends_before_it_touched_anything_closes_the_change(off, monkeypatch):
    """The change doesn't wait for anybody then. It says that nothing was changed, the bot stays on the team, and it can be
    asked for again."""
    file, asked = off.file.read_bytes(), off()["request_id"]
    with monkeypatch.context() as patch:
        _after(patch, operation, "_wait_for_commands")
        with pytest.raises(_Killed):
            off.computer.case.run_job()
    said = apply_or_continue(off.installation, expected_request_id=asked)
    assert said["dispatch"] == "nothing_pending" and "Nothing was stopped or changed." in said["message"]
    assert off.told()["off_change"] == {"request_id": asked, "bot": "rhea", "name": "Rhea", "folder": None, "state": "refused",
                                        "busy": []}
    assert off.file.read_bytes() == file and (off.folder / "rhea").is_dir() and not off.left.exists()
    assert taking_off(off.computer.root, TEAM) is None and off()["request_id"] != asked


def test_what_is_refused_before_any_card(off, monkeypatch):
    before, file, root = read_update(off.installation), off.file.read_bytes(), off.computer.root
    for code, how in (("no_team", dict(fleet="shop")), ("not_here", dict(ssh=object())), ("not_started", dict(state="prepared")),
                      ("no_bot", dict(name="max")), ("runs_team", dict(name="dee"))):
        off.refuses(code, **how)
    for takes in ("one_bot", "made_another_way", "two_bots"):
        with monkeypatch.context() as patch:
            patch.setattr(off_edit, "takes_off", lambda _team, takes=takes: takes)
            off.refuses(takes)
    with monkeypatch.context() as patch:
        patch.setattr(off_edit, "in_a_chat", lambda _team, bot: bot == "rhea")
        off.refuses("telegram")
    with monkeypatch.context() as patch:
        patch.setattr(off_edit, "as_made", lambda *_args: False)
        off.refuses("permissions")
    with monkeypatch.context() as patch:
        def differs(*_args):
            raise Differs("zoe", "expertise")
        patch.setattr(off_edit, "without", differs)
        assert off.refuses("team_file_differs") == {"bot": "zoe", "place": "expertise"}
    with monkeypatch.context() as patch:
        def waits(*_args):
            raise team_lead.RequestWaits("Add the shop page")
        patch.setattr(team_off, "_work", waits)
        assert off.refuses("request_waits") == {"task_title": "Add the shop page"}
    # One that runs, whoever it is; and one whose session is still there, or whose stop isn't through.
    for name in ("dee", "zoe", "rhea"):
        off.down.discard((TEAM, name))
        off.refuses("team_runs")
        off.down.add((TEAM, name))
        with monkeypatch.context() as patch:
            _state(patch, name, "stopping")
            off.refuses("still_stopping")
    # What can't be moved as it is.
    keys = bot_left.keys_of(root, TEAM, "rhea")
    keys.parent.mkdir(parents=True, exist_ok=True)
    keys.symlink_to(root)
    off.refuses("not_editable")
    keys.unlink()
    assert (read_update(off.installation), off.file.read_bytes()) == (before, file) and not off.left.exists()
    off.file.write_bytes(file + b"# by hand\n")
    off.refuses("team_file_edited")


def test_a_computer_without_the_rules_about_the_place_needs_its_update_first(off, monkeypatch):
    """Every bot on the computer has to have them before anything goes there."""
    with monkeypatch.context() as patch:
        patch.setattr(composer, "left_rules", lambda _root: ())
        off.refuses("team_file_edited")  # what is published isn't what its file gives
        patch.setattr(off_edit, "_as_published", lambda *_args: True)
        off.refuses("needs_update")
    assert off()["state"] == "bot_leaving"


def test_what_changed_while_the_card_was_open_changes_nothing(off, monkeypatch):
    before, file = read_update(off.installation), off.file.read_bytes()

    def waits(*_args):
        raise team_lead.RequestWaits("Add the shop page")
    changes = {
        "file": lambda patch: off.file.write_bytes(file + b"# by hand\n"),
        "owner": lambda patch: patch.setattr(team_answer, "_owner", lambda access: ("another", "binding")),
        "a request was approved": lambda patch: patch.setattr(team_off, "_work", lambda *_args: (0, {"perm_1": ("Page", "0" * 64)}))}
    for change in changes.values():
        with monkeypatch.context() as patch:
            off.refuses("preview_lapsed", cards=1, during=lambda: change(patch))
        assert read_update(off.installation) == before
        off.file.write_bytes(file)
    for code, change in (("team_runs", lambda patch: off.down.discard((TEAM, "zoe"))),
                         ("still_stopping", lambda patch: _state(patch, "zoe", "stopping")),
                         ("goal_unsent", lambda patch: patch.setattr(team_start, "finish_waits", lambda *_args: True)),
                         ("request_waits", lambda patch: patch.setattr(team_off, "_work", waits))):
        with monkeypatch.context() as patch:
            off.refuses(code, cards=1, during=lambda: change(patch))
        off.down.add((TEAM, "zoe"))
        assert read_update(off.installation) == before
    off.refuses("declined", cards=1, decline=True)
    assert read_update(off.installation) == before and off.told()["off_change"] is None and not off.left.exists()
    # Work that ended, and an approval that was used, change nothing that the card said.
    with monkeypatch.context() as patch:
        patch.setattr(team_off, "_work", lambda *_args: (2, {}))
        assert off(during=lambda: patch.setattr(team_off, "_work", lambda *_args: (1, {})))["state"] == "bot_leaving"
        assert off.channel.scopes[0]["open"] == 2


@pytest.mark.parametrize("name", ["zoe", "rhea"])
@pytest.mark.parametrize("late", [False, True])
def test_a_team_that_was_started_again_keeps_the_bot(off, monkeypatch, name, late):
    """Somebody pressed Start between the yes and the job, or while the job waited for what began before it. The service is
    simply there, as a script leaves it that a person runs without the command line (spin-up-bot.sh)."""
    file, asked = off.file.read_bytes(), off()["request_id"]
    unit = f"com.claudlobby.{TEAM}.{name}.service"

    def starts(*_args):
        off.native.states[unit] = "enabled loaded active"
        return False
    if late:
        monkeypatch.setattr(operation, "_wait_for_commands", starts)
    else:  # it is said at once, not after the wait for everybody on the computer
        starts()
        monkeypatch.setattr(operation, "_wait_for_all", lambda *_args: pytest.fail("waited"))
    off.ends(f"{TEAM}/{name} was not stopped")
    assert off.told()["off_change"] == {"request_id": asked, "bot": "rhea", "name": "Rhea", "folder": None, "state": "refused",
                                        "busy": [f"{TEAM}/{name}"]}
    assert off.file.read_bytes() == file and (off.folder / "rhea").is_dir() and not off.left.exists()
    assert off.native.states[unit].endswith(" active") and taking_off(off.computer.root, TEAM) is None
    # Nothing of it is left in the way: stopped again, the team can be asked again.
    off.native.states.pop(unit)
    again = off()
    assert again["state"] == "bot_leaving" and again["request_id"] != asked


@pytest.mark.parametrize("others_run", [False, True])
def test_a_file_that_somebody_saved_since_stops_it_before_the_folder_moves(off, monkeypatch, others_run):
    """An editor doesn't wait for the updater. Beside bots that run on, the look is at the team's file only."""
    file, asked, looks = off.file.read_bytes(), off()["request_id"], operation.look_before_publication

    def saved(plan, store):
        off.file.write_bytes(file + b"# by hand\n")
        looks(plan, store)
    with monkeypatch.context() as patch:
        patch.setattr(operation, "look_before_publication", saved)
        if others_run:
            patch.setattr(config_install, "_inputs_stand", lambda *_: None)
        off.ends("changed|change at")
    assert read_update(off.installation)["phase"] == "publish"
    assert (off.folder / "rhea/CLAUDE.md").is_file() and not off.left.exists()
    off.file.write_bytes(file)
    apply_or_continue(off.installation, expected_request_id=asked)
    if read_update(off.installation)["phase"] != "done":
        off.computer.case.run_job()
    assert read_update(off.installation)["phase"] == "done" and (off.left / asked / "bot/CLAUDE.md").is_file()


def test_a_folder_that_became_a_link_after_the_yes_is_left_alone(off):
    off()
    away = off.computer.root / "elsewhere"
    (off.folder / "rhea").rename(away)
    (off.folder / "rhea").symlink_to(away)
    off.ends("")
    (off.folder / "rhea").unlink()
    away.rename(off.folder / "rhea")
    assert off.told()["off_change"]["state"] == "refused" and not off.left.exists()


@pytest.mark.parametrize("which", ["rhea", "."], ids=["its folder", "the one above it"])
def test_a_folder_that_nobody_may_write_in_refuses_before_the_card_and_before_anything_stops(off, monkeypatch, which):
    """It can't be moved then, and once bots are down there would be no way on or back."""
    folder, stopped = off.folder / which, []
    monkeypatch.setattr(operation, "_mark_restarting", lambda *args, **how: stopped.append(args))
    folder.chmod(0o500)
    off.refuses("not_editable")
    folder.chmod(0o700)
    asked = off()["request_id"]
    states = dict(off.native.states)
    folder.chmod(0o500)
    off.ends("can't be changed by its own account")
    folder.chmod(0o700)
    change = off.told()["off_change"]
    assert (change["request_id"], change["state"]) == (asked, "refused")
    assert stopped == [] and off.native.states == states and not off.left.exists()
    assert (off.folder / "rhea/CLAUDE.md").is_file()


def test_a_folder_that_is_nowhere_goes_on_and_says_so(off, monkeypatch):
    asked = off()["request_id"]
    aside = operation._set_aside

    def gone(store, record):
        (off.folder / "rhea").rename(off.computer.root / "gone")
        aside(store, record)
    monkeypatch.setattr(operation, "_set_aside", gone)
    off.work()
    _finished(off, "rhea", asked)
    assert off.told()["off_change"]["folder"] is False
    assert [path.name for path in (off.left / asked).iterdir()] == ["left.json"]
    # A record of such a change that doesn't say what the bot leaves is nobody's.
    path = off.computer.root / "state/update.json"
    record = json.loads(path.read_bytes())
    del record["leaves"]
    path.write_text(json.dumps(record))
    with pytest.raises(git_update.UpdateError):
        read_update(off.installation)


def test_a_bot_of_another_team_restarts_only_where_its_place_in_the_start_order_changes(off, monkeypatch, tmp_path):  # noqa: F811
    """On Linux the bots of the whole computer wait for each other when it starts."""
    case, names = off.computer.case, ("lead", "engineer", "reviewer")
    _start(case, _second(case, "shop"))
    assert case.run_job()["phase"] == "done"
    can_look(case, off.computer.root, monkeypatch, tmp_path, {})
    for name in names:
        (off.computer.root / "local/shop/runtime/bots" / name / ".tmux-env").write_text("made up\n")

    def waits():
        folder = off.computer.root / "local/shop/runtime/bots"
        return {name: re.findall(r"/bin/sleep (\d+)", (folder / name / f"com.claudlobby.shop.{name}.service").read_text())
                for name in names}
    before, was = waits(), {name: case.native.states[f"com.claudlobby.shop.{name}.service"] for name in names}
    with monkeypatch.context() as patch:  # any other difference in another team's files has no line on the card
        patch.setattr(off_edit, "_starts_later", lambda *_args: False)
        off.refuses("permissions", "zoe")
    asked = off("zoe")["request_id"]
    named = {row["bot"] for row in off.channel.scopes[0]["bots"]}
    assert all(row["fleet"] == "shop" for row in off.channel.scopes[0]["bots"])
    stopped = []
    call = case.native.call

    def calls(function, *args, **how):
        if function == "svc_activation_pause":
            stopped.append(args[1])
        return call(function, *args, **how)
    case.native.call = calls
    off.work()
    _finished(off, "zoe", asked, others=("dee", "rhea"))
    after = waits()
    assert named == {name for name in names if before[name] != after[name]} and 0 < len(named) < 3
    units = {f"com.claudlobby.{fleet}.{name}.service" for fleet, bots in (("shop", names), (TEAM, ("dee", "zoe", "rhea"))) for name in bots}
    assert units & set(stopped) == {f"com.claudlobby.shop.{name}.service" for name in named}
    assert {name: case.native.states[f"com.claudlobby.shop.{name}.service"] for name in names} == was
    assert set(bot_left.left_rules(off.computer.root)) <= set(json.loads(
        (off.computer.root / "local/shop/runtime/bots/lead" / SETTINGS).read_text())["permissions"]["deny"])


def test_the_briefings_of_the_bot_go_with_it(off):
    """Somebody gave it one by hand, in the team's file."""
    case, document = off.computer.case, yaml.safe_load(off.file.read_bytes())
    document["fleet"]["bots"]["rhea"]["briefing"] = {"slots": {"morning": "*-*-* 08:30:00"}}
    off.file.write_bytes(yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode())
    assert case.update(git_update._head(case.installation))["phase"] == "done"
    jobs = {f"com.claudlobby.{TEAM}.briefing-rhea-morning.{kind}" for kind in ("service", "timer")}
    assert jobs <= case.native.states.keys() | {path.name for path in case.directory.iterdir()}
    asked = off()["request_id"]
    off.work()
    _finished(off, "rhea", asked)
    assert not jobs & {path.name for path in case.directory.iterdir()}
    assert not any(case.native.states.get(job, "").endswith(" active") for job in jobs)
    assert not any("briefing-rhea" in unit["source"] for unit in off.config()["units"])


def test_the_list_of_briefings_is_compared_unless_a_briefing_goes():
    files = {"DORMANT": 1, "BRIEFING_EXPECTED": 2, "com.claudlobby.shop.briefing-rhea-morning.timer": 3,
             "com.claudlobby.shop.manager-checkin.timer": 4}
    left = [set(projects_edit._other_timers({"files": files}, jobs)["files"]) for jobs in (GROWN_JOBS, ("briefing-rhea-morning",))]
    assert left == [{"BRIEFING_EXPECTED", "com.claudlobby.shop.briefing-rhea-morning.timer"},
                    {"com.claudlobby.shop.manager-checkin.timer"}]


def test_the_candidate_is_this_team_without_this_bot_and_nothing_else(off, monkeypatch):
    """What the updater rendered, changed in one place each: only the approved change gets through."""
    real, seen = off_edit.prove_candidate, {}

    def prove(current, candidate, rendered, edit, **how):
        monkeypatch.setattr(off_edit, "prove_candidate", real)
        real(current, candidate, rendered, edit, **how)
        units, after = candidate["units"], {change.target: change.after for change in rendered.changes}
        home = {bot: f"{off.folder}/{bot}" for bot in ("dee", "zoe", "rhea")}

        def changed(name, state):
            return SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content, changes=[
                replace(change, after=state) if change.target == name else change for change in rendered.changes])

        def other(bot, name):
            return changed(f"{home[bot]}/{name}", {**after[f"{home[bot]}/{name}"], "sha256": "0" * 64})
        (unit, *_) = [unit for unit in units if unit["bot"] == "zoe"]
        (gone, *_) = [unit for unit in current["units"] if unit["bot"] == "rhea"]
        kept = replace(next(change for change in rendered.changes if change.target == f"{home['zoe']}/CLAUDE.md"),
                       target=f"{home['rhea']}/CLAUDE.md")
        still = SimpleNamespace(effects=rendered.effects, inputs=rendered.inputs, content=rendered.content,
                                changes=[*rendered.changes, kept])
        tries = {
            "its service is still there": (units + [gone], rendered),
            "one service less": ([row for row in units if row["bot"] != "zoe"], rendered),
            "another service of another bot": ([{**row, "sha256": "0" * 64} if row is unit else row for row in units], rendered),
            "another name of a service": ([{**row, "label": "x"} if row is unit else row for row in units], rendered),
            "a file in its folder": (units, still),
            "the rules of the lead": (units, other("dee", SETTINGS)), "the rules of another bot": (units, other("zoe", SETTINGS)),
            "what another bot is told": (units, other("zoe", "CLAUDE.md"))}
        for what, (rows, files) in tries.items():
            try:
                real(current, {**candidate, "units": rows}, files, edit, **how)
            except MissionConflict:
                seen[what] = "refused"
            else:
                seen[what] = "taken"
        for what, wrong in (("other rights", {"rights": "0" * 64}), ("another bot", {"bot": "zoe"}), ("the lead", {"bot": "dee"})):
            try:
                off_edit.check_candidate(current, candidate, rendered, {**edit, **wrong}, package=how["package"],
                                         candidate_source=how["candidate_source"])
            except MissionConflict:
                seen[what] = "refused"
        with monkeypatch.context() as patch, pytest.raises(MissionConflict):  # who leaves is looked at by itself, too
            patch.setattr(off_edit, "prove_candidate", lambda *_args, proves, **_how: proves(None, None))
            off_edit.check_candidate(current, candidate, rendered, {**edit, "bot": "zoe"}, package=how["package"])
    monkeypatch.setattr(off_edit, "prove_candidate", prove)
    off()
    assert set(seen.values()) == {"refused"} and len(seen) == 11, seen


def test_only_this_bot_goes_from_the_registry():
    known = {"host_uid": "h", "fleets": {
        TEAM: {"fleet_uid": "f", "manager": "dee", "manager_uid": "1", "bots": {"dee": "1", "zoe": "2", "rhea": "3"}},
        "shop": {"fleet_uid": "g", "manager": "kay", "manager_uid": "4", "bots": {"kay": "4", "rhea": "3"}}}}
    edit = {"kind": "off", "fleet": TEAM, "bot": "rhea", "bot_uid": "3"}
    assert off_edit.identities_without(known, edit) == {**known, "fleets": {**known["fleets"], TEAM: {
        **known["fleets"][TEAM], "bots": {"dee": "1", "zoe": "2"}}}}
    for wrong in ({"bot": "zoe"}, {"bot_uid": "2"}, {"bot": "dee", "bot_uid": "1"}, {"fleet": "gone"}, {"bot": "max"}):
        with pytest.raises(MissionConflict):
            off_edit.identities_without(known, {**edit, **wrong})


def test_a_rule_that_no_line_of_the_card_stands_for_refuses(off, monkeypatch):
    before = read_update(off.installation)
    real = composer.render_bot_files

    def more(who, how):
        """From now on ``who`` has more in its rules as soon as Rhea is off the team."""
        def files_of(bot, fleet, *rest, **options):
            files = real(bot, fleet, *rest, **options)
            if bot.bot_id == who and "rhea" not in fleet.bots:
                settings = json.loads(files[SETTINGS].content)
                how(settings)
                files[SETTINGS] = replace(files[SETTINGS], content=json.dumps(settings))
            return files
        return files_of
    hows = [lambda settings: settings["permissions"]["allow"].append("Bash(*)"),
            lambda settings: settings["permissions"]["deny"].pop(), lambda settings: settings.update(enableAllProjectMcpServers=True)]
    for who in ("dee", "zoe"):
        for how in hows:
            with monkeypatch.context() as patch:
                patch.setattr(composer, "render_bot_files", more(who, how))
                off.refuses("permissions")
    assert read_update(off.installation) == before


def test_the_file_that_was_approved_is_the_one_that_is_written(off):
    off()
    record = read_update(off.installation)
    off_edit.reviewed_declaration(off.native.package, record)
    edit = record["mission_edit"]
    with pytest.raises(MissionConflict):
        off_edit.reviewed_declaration(off.native.package, {**record, "mission_edit": {**edit, "file": edit["file"] + "# more\n"}})
    taken = {"alias": "human:owner", "reason": "gone", "permissions": [{"id": "perm_1", "scope": "0" * 64}]}
    assert git_update._valid_edit(edit) and git_update._valid_edit({**edit, "taken_back": taken})
    for wrong in ({"bot_uid": ""}, {"bot": None}, {"restarts": None}, {"restarts": ["shop/a", "shop/a"]}, {"more": 1}, {"taken_back": {}},
                  *({"taken_back": {**taken, **one}} for one in ({"alias": ""}, {"permissions": []}, {"more": 1}, {
                      "permissions": [{"id": "perm_1", "scope": "0"}]}, {"permissions": taken["permissions"] * 2}))):
        assert not git_update._valid_edit({**edit, **wrong}), wrong


def test_a_version_that_does_not_know_the_kind_of_a_change_touches_nothing(off):
    """An older version that finds this record is in the same place as this one with a kind that comes after it."""
    off()
    path, file = off.computer.root / "state/update.json", off.file.read_bytes()
    record = json.loads(path.read_bytes())
    record["mission_edit"]["kind"] = "later"
    path.write_text(json.dumps(record))
    states, there = dict(off.native.states), sorted((off.folder / "rhea").rglob("*"))
    for reads in (lambda: read_update(off.installation), lambda: apply_or_continue(off.installation, expected_request_id=record["request_id"]),
                  lambda: git_update._run_native_update(off.installation)):
        with pytest.raises(git_update.UpdateError):
            reads()
    assert json.loads(path.read_bytes()) == record and off.file.read_bytes() == file and not off.left.exists()
    assert off.native.states == states and sorted((off.folder / "rhea").rglob("*")) == there
    # Nor does the look before a start read more into it: that is this version's own kind only.
    assert taking_off(off.computer.root, TEAM) is None


# --- its work and its approvals ---------------------------------------------------------------------


@pytest.fixture
def work(team, monkeypatch):  # noqa: F811
    """The team of tests/test_team_answer.py, whose records are real. ``work()`` is what the card counts for its lead."""
    uids = {bot: actor.uid for bot, actor in team.lead.bots.items()}
    monkeypatch.setattr(team_off, "_who", lambda *_args: (team.lead.host_uid, team.lead.fleet_uid, uids))

    def read(bot="manager"):
        return team_off._work(team.access, team.package, "example", bot)
    read.team, read.saved = team, []

    def take_back(taken, asked=None, bot="manager"):
        asked = {} if asked is None else asked
        team_off.take_back(team.access.root, team.package, "example", uids[bot], {
            "alias": ALIAS, "reason": team_off.REASON, "permissions": [{"id": one.permission_id, "scope": one.scope.digest} for one in taken]},
            asked, lambda: read.saved.append(dict(asked)))
        return asked
    read.take_back = take_back
    return read


def _approved(work, title="Add the shop page"):
    task = work.team.task(title)
    branch = f"task/{title.lower().replace(' ', '-')}"
    asked = work.team.ask_merge(task, branch, work.team.commit(branch, title[-4:]))
    _decide(work.team, asked, "approve")
    return asked


def test_the_card_counts_its_open_work_and_names_what_was_approved_and_not_used(work):
    assert work() == work("engineer") == (0, {})
    asked = _approved(work)
    assert work() == (0, {asked.permission_id: ("Add the shop page", asked.scope.digest)})
    assert work("engineer") == (1, {}) and work("reviewer") == (0, {})
    task = work.team.task("Fix the cart")
    waits = work.team.ask(task, "deploy", "shop")
    with pytest.raises(team_lead.RequestWaits) as refused:
        work()
    assert refused.value.data == {"task_title": "Fix the cart"}
    assert work("engineer") == (2, {})  # it isn't its request
    _decide(work.team, waits, "decline")
    assert set(work()[1]) == {asked.permission_id}


def test_what_was_approved_is_taken_back_once_in_the_owners_name(work):
    first, second = _approved(work), _approved(work, "Fix the cart")
    before = work.team.decisions()
    asked = work.take_back([first, second])
    assert work.team.decisions()[len(before):] == [("permission_revoked", ALIAS)] * 2 and work() == (0, {})
    # Each request had its number on record before it was used, and a second run asks nothing.
    assert [set(saved) for saved in work.saved] == [{first.permission_id}, {first.permission_id, second.permission_id}]
    assert work.take_back([first, second], asked) == work.saved[-1] and len(work.team.decisions()) == len(before) + 2
    # Only what this bot asked for is taken back.
    third = _approved(work, "Sort the shelves")
    assert work.take_back([third], bot="engineer") == {} and set(work()[1]) == {third.permission_id}


def test_a_run_cut_off_between_two_goes_on_with_the_same_numbers(work, monkeypatch):
    first, second = _approved(work), _approved(work, "Fix the cart")
    before, asked, real = len(work.team.decisions()), {}, permissions.decide_permission

    def dies(ctx, request_id, permission_id, **how):
        if permission_id == second.permission_id:
            raise _Killed
        return real(ctx, request_id, permission_id, **how)
    with monkeypatch.context() as patch:
        patch.setattr(permissions, "decide_permission", dies)
        with pytest.raises(_Killed):
            work.take_back([first, second], asked)
    numbers = dict(asked)
    assert set(numbers) == {first.permission_id, second.permission_id}
    assert work.take_back([first, second], asked) == numbers and len(work.team.decisions()) == before + 2


def test_an_approval_that_the_owner_took_back_or_that_was_used_is_left_as_it_is(work):
    gone, used = _approved(work), _approved(work, "Fix the cart")
    _decide(work.team, gone, "revoke")
    _, branch, commit = git_projects.parse_merge_target(used.scope.target)
    git_projects.merge_project(work.team.lead, str(uuid4()), work.team.project, branch=branch, commit=commit,
                               permission_id=used.permission_id, identity=("Manager", "manager@example.invalid"))
    before = work.team.decisions()
    assert work.take_back([gone, used]) == {} and work.team.decisions() == before


def test_a_number_that_something_else_has_is_replaced_once(work):
    first, second = _approved(work), _approved(work, "Fix the cart")
    asked = work.take_back([first])
    taken = asked[first.permission_id]
    asked = work.take_back([second], {second.permission_id: taken})
    assert asked[second.permission_id] != taken and work() == (0, {})


@pytest.mark.parametrize("aliases", [{}, {TEAM: "human:nobody"}], ids=["none", "one that the records don't know"])
def test_nothing_is_taken_back_without_a_name_to_do_it_in(off, monkeypatch, aliases):
    with monkeypatch.context() as patch:
        patch.setattr(team_off, "_work", lambda *_args: (1, {"perm_1": ("Add the page", "0" * 64)}))
        patch.setattr(team_answer, "_aliases", lambda access, installation: (aliases, set()))
        off()
    card = off.channel.scopes[0]
    assert (card["taken_back"], card["taken_back_more"], card["takes_back"]) == (["Add the page"], 0, False)
    assert read_update(off.installation)["mission_edit"]["taken_back"] is None


def test_what_the_card_named_is_taken_back_before_the_change_is_done(off, monkeypatch):
    seen = []
    many = {f"perm_{n:02}": (f"Page {n}", f"{n:064x}") for n in range(12)}
    monkeypatch.setattr(team_off, "_work", lambda *_args: (0, many))
    monkeypatch.setattr(team_answer, "_aliases", lambda access, installation: ({TEAM: "human:owner"}, {TEAM}))
    monkeypatch.setattr(team_answer, "_context", lambda root, package, fleet, alias: None)
    monkeypatch.setattr(team_off, "take_back", lambda root, package, fleet, bot, taken, asked, save: seen.append(
        (fleet, bot, taken, read_update(off.installation)["phase"], (off.folder / "rhea").exists())))
    number = off.config()["identities"]["fleets"][TEAM]["bots"]["rhea"]
    off()
    card = off.channel.scopes[0]
    assert (len(card["taken_back"]), card["taken_back_more"], card["takes_back"]) == (10, 2, True)
    assert seen == [] and off.work()["phase"] == "done"
    ((fleet, bot, taken, phase, there),) = seen
    assert (fleet, bot, phase, there) == (TEAM, number, "restore", False) and taken == {
        "alias": "human:owner", "reason": "The bot was taken off its team.",
        "permissions": [{"id": request, "scope": scope} for request, (_, scope) in sorted(many.items())]}
