"""`host update apply` and `claudlobby update` name the notes to leave a bot alone that they end (#4075), once, before
any bot is stopped. The computer is made up. Its team, its notes and the way from the first stage to the terminal are
the real ones.
"""

import json
import os
from types import SimpleNamespace

import pytest

from claudlobby import directory, git_update as updater, leave_alone, update_notes
from claudlobby.git_update import read_update
from claudlobby.stop_record import RECORD_NAME, write_line
from tests.prepared_computer import saved_copies_unchanged  # noqa: F401
from tests.test_team_add import _package
from tests.test_update_later_version import _update, case as later  # noqa: F401
from tests.test_update_nothing_to_do import _apply, _with_installation, case, newest  # noqa: F401
from tests.test_update_operation import _reads_the_levels, _recorded_source
from tests.test_update_promotion import _settings_command

NOTE = "to be left alone"
LAST = " No bot is stopped yet; Ctrl-C ends the preparation."


def _leave(case, bot, reason="looking into a hang", by="operator"):  # noqa: F811
    return leave_alone.leave(case.folder(bot), by=by, reason=reason, seconds=4 * 3600)


def _one(case, bot, note):  # noqa: F811
    return (f"1 bot has a note {NOTE}. If it runs, this update restarts it too, and that ends its note: "
            f"{case.team}/{bot}, until {note.end} (set by {note.by}): {note.reason}.{LAST}")


def _told(capsys):
    """The lines on standard error that are about a note."""
    return [line for line in capsys.readouterr().err.splitlines() if NOTE in line]


# On the terminal

@pytest.mark.parametrize("named", [True, False])
def test_apply_names_the_note_once_and_before_it_begins(newest, monkeypatch, capsys, named):  # noqa: F811
    """With a commit, and without one where there is something to do."""
    note, before = _leave(newest, newest.bots[0]), read_update(newest.installation)["request_id"]
    newest.sessions[newest.bots[1]] = "unknown"  # something to do
    say, seen = updater._say, []

    def says(line):
        seen.append((line, read_update(newest.installation)["request_id"]))
        say(line)
    monkeypatch.setattr(updater, "_say", says)
    assert _apply(newest, newest.newest if named else None)["job"] == {"dispatch": "started"}
    assert _told(capsys) == [_one(newest, newest.bots[0], note)]
    at, = (at for at, (line, _) in enumerate(seen) if NOTE in line)
    assert seen[at][1] == before  # nothing is on record for this update yet
    assert named or seen[at - 1][0].endswith("So the update goes on.")


def test_an_update_with_nothing_to_do_names_nothing(newest, capsys):  # noqa: F811
    _leave(newest, newest.bots[0])
    assert _apply(newest)["dispatch"] == "nothing_to_do" and _told(capsys) == []


def test_an_update_that_goes_on_names_nothing(newest, capsys):  # noqa: F811
    """It can have stopped bots by then, so that none is stopped yet would not be true."""
    with updater.UpdateStore(newest.installation) as store:
        record = store.load()
        record["health_errors"] = {"bot:web-app/lead": "it is down"}
        store.save(record)
    _leave(newest, newest.bots[0])
    _apply(newest)
    assert _told(capsys) == []


def test_in_json_the_line_goes_to_standard_error(newest, monkeypatch, capsys):  # noqa: F811
    note = _leave(newest, newest.bots[0])
    monkeypatch.setattr(updater.runpy, "run_path", _with_installation(newest))
    assert updater.main(["--root", str(newest.root), "host", "update", "apply", newest.newest, "--json"]) == 0
    said = capsys.readouterr()
    assert json.loads(said.out)["job"] == {"dispatch": "started"} and NOTE not in said.out
    assert _one(newest, newest.bots[0], note) in said.err.splitlines()


@pytest.mark.parametrize("fails", ["the teams", "the note", "an older answer"])
def test_a_look_that_fails_holds_no_update_back(newest, monkeypatch, capsys, fails):  # noqa: F811
    _leave(newest, newest.bots[0])

    def broken(*_args, **_named):
        raise RuntimeError("made up")
    if fails == "an older answer":  # the stage of another version doesn't have the line
        stage = updater._application_stage

        def older(store, name, **named):
            answer = stage(store, name, **named)
            assert name != "authorize" or answer.pop("notes_it_ends")
            return answer
        monkeypatch.setattr(updater, "_application_stage", older)
    else:
        monkeypatch.setattr(update_notes, "published_directory" if fails == "the teams" else "standing", broken)
    assert _apply(newest, newest.newest)["job"] == {"dispatch": "started"}
    assert _told(capsys) == []


def _seen(case, monkeypatch):  # noqa: F811
    """The look finds the made-up computer's team."""
    package, resolve = _package(case), directory.resolve_paths
    monkeypatch.setattr(directory, "resolve_paths", lambda **asked: resolve(**{**asked, "package": package}))
    monkeypatch.setattr(directory, "is_generated_caller", lambda: False)
    context = directory.published_directory(case.root).contexts[0]
    case.team, case.bots, case.folder = context.fleet.name, sorted(context.fleet.bots), context.paths.bot_runtime


def test_update_names_the_note_that_it_ends(later, monkeypatch, capsys):  # noqa: F811
    _seen(later, monkeypatch)
    note, said = _leave(later, later.bots[0]), []
    monkeypatch.setattr(updater, "_say", said.append)
    code, answer = _update(later, monkeypatch, capsys, "--json")
    assert code == 0 and len(answer.splitlines()) == 1 and json.loads(answer)["outcome"] == "updated"
    assert [line for line in said if NOTE in line] == [_one(later, later.bots[0], note)]
    assert leave_alone.standing(later.folder(later.bots[0])) is None


def test_a_bot_without_a_session_is_not_started_and_keeps_its_note(later, monkeypatch, capsys):  # noqa: F811
    """The line names it too, without a look for its session, and says that the update restarts those that run."""
    _seen(later, monkeypatch)
    (runs, gone), units, said = later.bots[:2], later.native.states, []
    name = f"com.claudlobby.{later.team}.{gone}"
    unit, = (unit for unit in units if unit.split("/")[-1].removesuffix(".service") == name)
    units[unit] = "enabled loaded inactive"
    for bot in (runs, gone):
        _leave(later, bot)
    monkeypatch.setattr(updater, "_say", said.append)
    assert _update(later, monkeypatch, capsys, "--json")[0] == 0
    line, = (line for line in said if NOTE in line)
    assert line.startswith(f"2 bots have a note {NOTE}. This update restarts those that run, and that ends their ")
    assert f"{later.team}/{runs}, " in line and f"{later.team}/{gone}, " in line
    assert leave_alone.standing(later.folder(runs)) is None
    assert leave_alone.standing(later.folder(gone)) is not None and units[unit] == "enabled loaded inactive"


def test_config_apply_names_nothing(tmp_path, monkeypatch, capsys):
    from tests.test_update_addition import _boots_again, _computer

    case = _computer(tmp_path, monkeypatch, owner="on")  # noqa: F811
    _reads_the_levels(monkeypatch)
    _boots_again(case)
    _recorded_source(case, tmp_path)
    _seen(case, monkeypatch)
    _leave(case, case.bots[0])
    assert NOTE in update_notes.notes_it_ends(case.root)
    manifest, said = case.root / "local/web-app/fleet.yaml", []
    manifest.write_bytes(manifest.read_bytes() + b"\n# later\n")
    monkeypatch.setattr(updater, "_say", said.append)
    code, answer = _settings_command(case, monkeypatch, capsys, "config", "apply")
    assert code == 6 and answer["outcome"] == "review_needed"
    assert not [line for line in said if NOTE in line]


# The words

@pytest.fixture
def bots(tmp_path, monkeypatch):
    """Makes the published teams: `bots("acme/ada", …)` gives each one's folder."""
    def made(*names):
        teams = {}
        for name in names:
            team, bot = name.split("/")
            teams.setdefault(team, {})[bot] = folder = tmp_path / name
            (folder / "data").mkdir(parents=True)
        monkeypatch.setattr(update_notes, "published_directory", lambda _root: SimpleNamespace(contexts=tuple(
            SimpleNamespace(fleet=SimpleNamespace(name=team, bots=teams[team]),
                            paths=SimpleNamespace(bot_runtime=teams[team].__getitem__)) for team in sorted(teams))))
        return [tmp_path / name for name in names]
    return made


def _note(folder, by="operator", reason="looking into a hang", hours=4):
    return leave_alone.leave(folder, by=by, reason=reason, seconds=hours * 3600).end


def test_each_note_is_named_with_its_end_who_set_it_and_why(bots, tmp_path):
    bo, ada, zoe = bots("acme/bo", "acme/ada", "bakery/zoe")
    ends = [_note(ada), _note(bo, "bot:acme/ari", "comparing two runs.", 7), _note(zoe, hours=1)]
    assert update_notes.notes_it_ends(tmp_path) == (
        f"3 bots have a note {NOTE}. This update restarts those that run, and that ends their notes: acme/ada, "
        f"until {ends[0]} (set by operator): looking into a hang; acme/bo, until {ends[1]} (set by bot:acme/ari): "
        f"comparing two runs; bakery/zoe, until {ends[2]} (set by operator): looking into a hang.{LAST}")


def test_only_a_note_that_stands_and_that_the_update_ends_is_named(bots, tmp_path):
    stopped, over, without = bots("acme/ada", "acme/bo", "acme/cy")
    _note(stopped)
    write_line(stopped, RECORD_NAME, {"by": "operator"})
    _note(over)
    (over / "data/.spawn").touch()  # its new session, a moment after the note
    os.utime(over / "data/.spawn", ((over / "data/.leave-alone").stat().st_mtime + 5,) * 2)
    assert leave_alone.standing(stopped) is not None  # it stays: the update doesn't start this bot
    assert update_notes.notes_it_ends(tmp_path) is None


@pytest.mark.parametrize("what", ["other words", "a hidden character"])
def test_nothing_of_a_note_that_cannot_be_read_is_shown(bots, tmp_path, what):
    ada, = bots("acme/ada")
    _note(ada, reason="made up")
    path = ada / "data/.leave-alone"
    hidden = path.read_text().replace("made up", "made\\u001b[2Jup")
    path.write_text("made up\n" if what == "other words" else hidden)
    until = leave_alone.standing(ada).end
    assert update_notes.notes_it_ends(tmp_path) == (
        f"1 bot has a note {NOTE}. If it runs, this update restarts it too, and that ends its note: acme/ada, "
        f"until {until} (its note can't be read).{LAST}")


@pytest.mark.parametrize("count", [5, 6, 8])
def test_after_five_notes_the_line_says_how_many_more_there_are(bots, tmp_path, count):
    for folder in bots(*(f"acme/bot{at}" for at in range(count))):
        _note(folder)
    line = update_notes.notes_it_ends(tmp_path)
    assert line.startswith(f"{count} bots have a note") and line.count("(set by operator)") == 5
    assert "acme/bot4" in line and "acme/bot5" not in line
    more = f"; and {count - 5} more. claudlobby --fleet TEAM fleet status shows every note of a team."
    assert line.endswith((more if count > 5 else "looking into a hang.") + LAST)
