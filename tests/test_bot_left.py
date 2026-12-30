"""Where the folder and the keys of a bot go that was taken off its team (claudlobby/bot_left.py), the two rules that every
bot has about that place, and what no longer starts while such a change is under way."""
import json
import os
from pathlib import Path
import stat

import pytest

from claudlobby import bot_left, planned_restart
from claudlobby.bot_left import Unmovable, keys_of, left_rules, refuse_unmovable, set_aside
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_stop import worker  # noqa: F401
from tests.test_team_from_choices import _choices, _marks, made  # noqa: F401

NOTE = {"fleet": "shop", "bot": "cara"}


class Left:
    """A computer with one bot's folder and its keys, and ``left()``: what is in the change's place."""

    def __init__(self, root):
        self.root = Path(os.path.realpath(root)) / "data"
        self.home, self.keys = self.root / "local/shop/runtime/bots/cara", keys_of(self.root, "shop", "cara")
        for folder, name in ((self.home, "CLAUDE.md"), (self.keys, "shop.json")):
            folder.mkdir(parents=True)
            (folder / name).write_text(name)
        self.place = self.root / bot_left.FOLDER

    def refuse(self):
        refuse_unmovable(self.root, self.home, self.keys)

    def aside(self, number="one"):
        return set_aside(self.root, number, self.home, self.keys, NOTE)

    def left(self, name="one"):
        return sorted(str(path.relative_to(self.place / name)) for path in (self.place / name).rglob("*"))


ALL = ["bot", "bot/CLAUDE.md", "keys", "keys/shop.json", "left.json"]


@pytest.fixture
def left(tmp_path):  # noqa: F811
    return Left(tmp_path)


def test_everything_goes_to_its_place_and_a_second_run_changes_nothing(left):
    left.refuse()
    assert not left.place.exists()
    (left.home / "link").symlink_to("/nowhere")
    assert left.aside() is True and left.left() == sorted([*ALL, "bot/link"])
    assert not left.home.exists() and not left.keys.exists() and json.loads((left.place / "one/left.json").read_text()) == NOTE
    assert {stat.S_IMODE(path.stat().st_mode) for path in (left.place, left.place / "one")} == {0o700}
    before = {path: path.lstat() for path in left.place.rglob("*")}
    assert left.aside() is True and {path: path.lstat() for path in left.place.rglob("*")} == before


@pytest.mark.parametrize("cut", ["_place", "_move"])
def test_a_run_that_was_cut_off_goes_on_in_the_same_place(left, monkeypatch, cut):
    real = getattr(bot_left, cut)

    def dies(*args):
        real(*args)
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(bot_left, cut, dies)
        with pytest.raises(KeyboardInterrupt):
            left.aside()
    assert left.aside() is True and left.left() == ALL and len(list(left.place.iterdir())) == 1


def test_what_is_not_there_is_left_out(left):
    """A bot without keys; and one whose folder is gone: that is said, and the change goes on."""
    (left.keys / "shop.json").unlink()
    left.keys.rmdir()
    left.refuse()
    assert left.aside() is True and left.left() == ["bot", "bot/CLAUDE.md", "left.json"]
    assert left.aside("two") is False and left.left("two") == ["left.json"]


def test_something_that_turned_up_in_the_old_place_since_goes_beside_it(left):
    assert left.aside()
    left.home.mkdir()
    (left.home / "late.log").write_text("x")
    assert left.aside() is True and left.left() == ["bot", "bot-2", "bot-2/late.log", *ALL[1:]]


def test_a_place_that_somebody_else_has_is_left_alone(left):
    """The change has to come to its end by then, so it takes the next free one."""
    left.place.mkdir(mode=0o700)
    (left.place / "one").write_text("mine")
    (left.place / "one-2").mkdir()
    (left.place / "one-2").chmod(0o755)
    assert left.aside() is True and left.left("one-3") == ALL
    assert (left.place / "one").read_text() == "mine" and list((left.place / "one-2").iterdir()) == []
    assert left.aside() is True and len(list(left.place.iterdir())) == 3


@pytest.mark.parametrize("which", ["home", "keys", "place"])
@pytest.mark.parametrize("how", ["a link", "behind a link", "behind a link further up", "a file"])
def test_a_link_or_a_file_in_its_place_is_refused_before_anything_is_done(left, which, how):
    path = getattr(left, which)
    if which == "place":
        path.mkdir(mode=0o700)
    away = left.root.parent / "away"
    if how.startswith("behind a link"):
        above = path.parent.parent if how.endswith("further up") else path.parent
        above.rename(away)
        above.symlink_to(away)
    else:
        path.rename(away)
        path.symlink_to(away) if how == "a link" else path.write_text("x")
    with pytest.raises(Unmovable):
        left.refuse()
    assert not (left.root / bot_left.FOLDER / "one").exists()


def test_a_place_open_to_others_or_a_folder_that_is_gone_is_refused(left):
    left.place.mkdir()
    left.place.chmod(0o755)
    with pytest.raises(Unmovable, match="open to others"):
        left.refuse()
    left.place.chmod(0o700)
    left.refuse()
    left.home.rename(left.root / "gone")
    with pytest.raises(OSError):
        left.refuse()


@pytest.mark.parametrize("which", ["home", "keys", "place", "the bots", "the keys of the team"])
def test_a_folder_that_nobody_may_write_in_is_refused(left, which):
    """Nothing can take it to another place, and by then the bots that restart would be down."""
    left.place.mkdir(mode=0o700)
    path = {"the bots": left.home.parent, "the keys of the team": left.keys.parent}.get(which) or getattr(left, which)
    path.chmod(0o500)
    with pytest.raises(Unmovable, match="can't be changed by its own account"):
        left.refuse()
    path.chmod(0o700)
    left.refuse()
    assert left.aside() is True


@pytest.mark.parametrize("which", ["home", "keys", "place"])
def test_another_disk_is_refused(left, monkeypatch, which):
    """One rename moves it, or nothing does: a copy could be cut off half way."""
    left.place.mkdir(mode=0o700)
    there, real = getattr(left, which), Path.lstat

    def lstat(path):
        info = real(path)
        return os.stat_result((*info[:2], info.st_dev + 1, *info[3:])) if path == there else info
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(Unmovable, match="another disk"):
        left.refuse()


def test_a_folder_above_that_became_a_link_meanwhile_stops_it(left):
    away = left.root.parent / "away"
    left.home.parent.rename(away)
    left.home.parent.symlink_to(away)
    with pytest.raises(Unmovable, match="became a link"):
        left.aside()
    assert (away / "cara/CLAUDE.md").is_file()


def test_every_bot_has_the_two_rules_about_the_place_and_nothing_else_is_new(made, monkeypatch):  # noqa: F811
    """A bot that leads, one that is led, one that works alone, and those of a team that was made by hand. The rules name the
    place in full, whether or not it is there."""
    from claudlobby import composer
    teams = [made(_choices(_marks("online-store"), team="online-store")), made(_choices(["cast.ivo"]))]
    paths = teams[0][2]
    for fleet in (teams[0][1], teams[1][1], _by_hand(made)):
        rules = set(left_rules(paths.root))
        assert rules == {f"{tool}(/{paths.root}/state/left/**)" for tool in ("Read", "Edit")} and paths.root.is_absolute()
        assert not (paths.root / bot_left.FOLDER).exists()
        for bot in fleet.bots.values():
            now = composer.compose_settings_local(bot, fleet, paths)
            with monkeypatch.context() as patch:
                patch.setattr(composer, "left_rules", lambda _root: ())
                before = composer.compose_settings_local(bot, fleet, paths)
            gained = set(now["permissions"]["deny"]) - set(before["permissions"].get("deny", ()))
            assert gained == rules
            now["permissions"]["deny"] = [rule for rule in now["permissions"]["deny"] if rule not in rules]
            assert now == before


def _by_hand(made):  # noqa: F811
    """A team that somebody wrote by hand: two bots, no rules of its own, none of the marks that the workspace puts in."""
    from claudlobby.config import load_fleet_snapshot
    file = b"fleet:\n  name: by-hand\n  manager: kay\n  bots:\n    kay: {expertise: [lead]}\n    max: {expertise: [builder]}\n"
    return load_fleet_snapshot(made.folder / "fleet.yaml", file, None)[0]


# --- while such a change is under way -----------------------------------------------------------------


def _change(root, **more):
    """The record of an update as the updater keeps it, as far as a start reads it."""
    record = {"schema": 1, "maintenance": False, "phase": "prepare",
              "mission_edit": {"kind": "off", "fleet": "example", "bot": "worker-b"}, **more}
    path = Path(root) / "state/update.json"
    path.write_text(json.dumps(record))
    return path


@pytest.mark.parametrize("verb", [["start"], ["restart"], ["start", "--fresh"]], ids=" ".join)
def test_no_bot_of_the_team_starts_until_the_change_is_through(worker, verb):  # noqa: F811
    worker.call("bot", "stop", "worker", "--now")
    worker.native.actions.clear()
    record = _change(worker.root)
    refused = worker.call("bot", verb[0], "worker", *verb[1:], expected=4)
    assert "a bot is being taken off example; start it when that is done" in refused["error"]["message"]
    assert worker.native.actions == [] and (worker.dir / "data/.stopped").exists()
    record.unlink()
    worker.call("bot", "start", "worker", *verb[1:])
    assert "start" in worker.native.actions


def test_a_whole_team_does_not_start_either_and_every_stop_goes_on(worker):  # noqa: F811
    record = _change(worker.root)
    worker.call("bot", "stop", "worker", "--now")
    assert worker.native.actions == ["stop"]
    refused = worker.call("fleet", "start", expected=4)
    assert "a bot is being taken off example" in json.dumps(refused) and worker.native.actions == ["stop"]
    record.unlink()


def test_a_change_that_begins_while_a_bot_is_brought_back_is_heeded_before_the_effect(worker, monkeypatch):  # noqa: F811
    worker.call("bot", "stop", "worker", "--now")
    worker.native.actions.clear()
    call = worker.native.call

    def begins(function, *args, **kwargs):
        if function == "svc_activation_bot_fence":
            _change(worker.root)
        return call(function, *args, **kwargs)
    monkeypatch.setattr(worker.native, "call", begins)
    refused = worker.call("bot", "start", "worker", expected=4)
    assert "is being taken off example" in refused["error"]["message"] and worker.native.actions == []


@pytest.mark.parametrize("what", [
    {"phase": "done"}, {"mission_refused": True}, {"waited_out": {"up": True, "busy": ["example/worker"], "can_close": False}},
    {"mission_edit": {"kind": "off", "fleet": "shop", "bot": "cara"}},
    {"mission_edit": {"kind": "bot", "fleet": "example", "name": "cara"}}, {"mission_edit": None}, "not a record", None],
    ids=["through", "refused", "given up and not closed yet", "another team", "another change", "an ordinary update", "can't be read", "a folder"])
def test_anything_else_holds_no_start_back(worker, what):  # noqa: F811
    """Also a record that can't be read: this look must never keep all bots down."""
    worker.call("bot", "stop", "worker", "--now")
    path = Path(worker.root) / "state/update.json"
    path.unlink(missing_ok=True)
    if what is None:
        path.mkdir()
    elif isinstance(what, str):
        path.write_text(what)
    else:
        _change(worker.root, **what)
    assert planned_restart.taking_off(worker.root, "example") is None
    if not isinstance(what, dict):  # every command refuses such a record by itself, as it did before
        assert "taken off" not in worker.call("bot", "start", "worker", expected=4)["error"]["message"]
        path.rmdir() if what is None else path.unlink()
    worker.call("bot", "start", "worker")
    assert worker.native.actions == ["stop", "start"]
