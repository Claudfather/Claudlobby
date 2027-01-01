"""`host update history` (#2811): which version was on this computer when. Every repository and record here is made up."""

from datetime import datetime
import json
import os
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import update_history
from claudlobby.standalone import installation as installations
from claudlobby.__main__ import main
from claudlobby.git_update import UpdateStore
from claudlobby.task_queries import PastMomentError, past_moment

A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
NONE = "0" * 40
WHO = "Somebody Else <somebody@example.com>"


def at(clock, day=1):
    """Epoch seconds of a made-up day in May 2026."""
    return int(datetime.fromisoformat(f"2026-05-{day:02}T{clock}+00:00").timestamp())


def told(clock, day=1):
    return f"2026-05-{day:02}T{clock}Z"


class Computer:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.app, self.data, self.capsys, self.monkeypatch = tmp_path / "app", tmp_path / "data", capsys, monkeypatch
        self.source, self.state = self.app / "src", self.data / "state"
        (self.source / ".git/logs").mkdir(parents=True)
        self.state.mkdir(parents=True)
        (self.app / "installation.json").write_text(json.dumps({"schema": 1, "data_root": str(self.data)}))
        monkeypatch.setenv("CLAUDLOBBY_INSTALLATION", str(self.app))
        monkeypatch.delenv("CLAUDLOBBY_ROOT", raising=False)
        self.now = None
        monkeypatch.setattr(update_history, "checkout_revision", self.revision)

    def revision(self, source):
        assert source == self.source
        if self.now is None:
            raise installations.InstallationError("no Git here")
        return self.now

    def log(self, *lines, now=...):
        """Each line: the version before, the version after, epoch seconds, Git's words."""
        text = "".join(f"{old} {new} {WHO} {when} +0200\t{words}\n" for old, new, when, words in lines)
        (self.source / ".git/logs/HEAD").write_text(text)
        self.now = lines[-1][1] if now is ... else now

    def record(self, before, target, *, started=None, ended=None, **fields):
        request = str(uuid4())
        (self.state / "update.json").write_text(json.dumps({
            "schema": 1, "installation": str(self.app), "data_root": str(self.data), "request_id": request,
            "phase": "done", "maintenance": False, "before": before, "target": target, "config_fingerprint": "f" * 64,
            "scope": {}, "quiet": {}, "git_complete": True, "health_errors": {}, "config_committed": True, "stage_error": None,
            "dependencies": {"path": "requirements-runtime.lock", "before": "1" * 64, "target": "1" * 64, "prepared": False},
            "coverage": {"request_id": request, "fenced": {"at": started, "monotonic": 1.0}, "units": {}},
            "job_dispatch": {"state": "finished", "attempt": 1},
            "job_outcome": None if ended is None else {"attempt": 1, "at": ended, "result": "finished"}, **fields}))
        return request

    def close(self, target, when, reason):
        request = str(uuid4())
        (self.state / "closed-updates").mkdir(exist_ok=True)
        (self.state / f"closed-updates/{request}.json").write_text(json.dumps(
            {"request_id": request, "target": target, "at": when, "reason": reason}))
        return request

    def ended(self, before, target, started, ended, request=None):
        """The small file that the updater keeps of an update once the next one has begun."""
        request = request or str(uuid4())
        (self.state / "ended-updates").mkdir(exist_ok=True)
        (self.state / f"ended-updates/{request}.json").write_text(json.dumps(
            {"request_id": request, "from": before, "to": target, "started": started, "ended": ended, "result": "finished"}))
        return request

    def begin(self, before, target):
        """The updater's own save of a new update over the one on record."""
        with UpdateStore(installations.read_installation(self.app)) as store:
            record = store.load()
            store.save(record)  # a save of the same update keeps nothing
            assert not (self.state / f"ended-updates/{record['request_id']}.json").exists()
            fresh = {key: record[key] for key in ("schema", "installation", "data_root", "scope", "quiet", "dependencies")}
            fresh |= {"request_id": str(uuid4()), "before": before, "target": target, "phase": "prepare", "maintenance": False,
                      "finalized": False, "config_fingerprint": None, "git_complete": False}
            store.save(fresh)
            store.save(fresh)
        return fresh["request_id"]

    def ask(self, *words, code=0):
        self.capsys.readouterr()
        assert main(["--root", str(self.data), "host", "update", "history", *words, "--json"]) == code
        answer = json.loads(self.capsys.readouterr().out)
        return answer["data"] if code == 0 else answer["error"]

    def read(self, *words):
        self.capsys.readouterr()
        assert main(["--root", str(self.data), "host", "update", "history", *words]) == 0
        return self.capsys.readouterr().out.splitlines()


@pytest.fixture
def computer(tmp_path, monkeypatch, capsys):
    return Computer(tmp_path, monkeypatch, capsys)


def usual(computer):
    """Installed, two updates, and a change by hand between them."""
    computer.log((NONE, A, at("10:00:19"), "checkout: moving from master to " + A),
                 (A, B, at("07:44:02", 8), f"merge {B}: Fast-forward"), (B, C, at("18:05:11", 9), "commit: a secret plan"),
                 (C, D, at("09:12:40", 14), f"merge {D}: Fast-forward"))


def test_the_list_has_each_version_with_its_time_and_who_changed_it_the_newest_first(computer):
    usual(computer)
    request = computer.record(C, D, started=at("09:01:12", 14), ended=at("09:28:33", 14))
    closed = computer.close(B, at("11:02:33", 12), "A file changed. No bot was stopped.")
    data = computer.ask()
    assert data["record_starts"] == "2026-05-01T10:00:19.000000Z" and data["version_now"] == D and data["older_version"] is None
    assert [(one["version"], one["since"], one["until"], one["by"], one["action"]) for one in data["versions"]] == [
        (D, told("09:12:40", 14), None, "update", None), (C, told("18:05:11", 9), told("09:12:40", 14), "hand", "commit"),
        (B, told("07:44:02", 8), told("18:05:11", 9), "update", None), (A, told("10:00:19"), told("07:44:02", 8), "install", None)]
    assert data["updates"] == [{"request_id": request, "from": C, "to": D, "started": told("09:01:12", 14),
                                "ended": told("09:28:33", 14), "result": "finished"}]
    assert data["closed"] == [{"request_id": closed, "version": B, "at": told("11:02:33", 12),
                               "reason": "A file changed. No bot was stopped."}]
    assert data["unread"] == []
    assert computer.read() == [
        "2026-05-14T09:12:40Z  ddddddddd  update  there now", "2026-05-09T18:05:11Z  ccccccccc  by hand (commit)",
        "2026-05-08T07:44:02Z  bbbbbbbbb  update", "2026-05-01T10:00:19Z  aaaaaaaaa  installed",
        "After a change by hand, bots that ran kept the version from before until they started again.",
        "Updates, each from its first stop to its end:",
        "ccccccccc to ddddddddd: 2026-05-14T09:01:12Z to 2026-05-14T09:28:33Z, finished.",
        "Closed, nothing changed:", "2026-05-12T11:02:33Z  bbbbbbbbb  A file changed. No bot was stopped.",
        "This computer's record starts at 2026-05-01T10:00:19.000000Z."]


@pytest.mark.parametrize("words", [(), ("--as-of", told("20:00:00", 9))])
def test_no_name_address_or_typed_text_of_gits_log_is_in_an_answer(computer, words):
    usual(computer)
    said = json.dumps(computer.ask(*words)) + "\n".join(computer.read(*words))
    for word in ("Somebody", "example.com", "secret plan", "moving from"):
        assert word not in said


@pytest.mark.parametrize("words, by, action", [
    (f"merge {B}: Fast-forward", "update", None), ("merge a-branch: Fast-forward", "hand", "merge"),
    (f"merge {C}: Fast-forward", "hand", "merge"), ("reset: moving to HEAD~1", "hand", "reset"),
    ("commit (amend): words", "hand", "commit"), ("checkout: moving from main to other", "hand", "checkout"),
    ("pull: Fast-forward", "hand", "other"), ("", "hand", "other"), ("Committed by a script", "hand", "other")])
def test_only_the_updaters_own_merge_counts_as_an_update(computer, words, by, action):
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("11:00:00"), words))
    assert [(one["by"], one["action"]) for one in computer.ask()["versions"]] == [(by, action), ("install", None)]


def test_a_time_gets_the_version_that_was_there_then_to_the_second(computer):
    usual(computer)
    for asked, version in ((told("10:00:19"), A), (told("07:44:01", 8), A), (told("07:44:02", 8), B),
                           ("2026-05-08T09:44:02+02:00", B), ("2026-05-08T09:44:01.999999+02:00", A), (told("00:00:00", 20), D)):
        assert computer.ask("--as-of", asked)["version"] == version, asked
    data = computer.ask("--as-of", "2026-05-08T09:44:02+02:00")
    assert data == {"as_of": "2026-05-08T07:44:02.000000Z", "record_starts": "2026-05-01T10:00:19.000000Z", "version": B,
                    "since": told("07:44:02", 8), "until": told("18:05:11", 9), "by": "update", "action": None,
                    "during_update": None, "unread": []}
    assert computer.read("--as-of", told("00:00:00", 9)) == [
        f"{B}  from 2026-05-08T07:44:02Z to 2026-05-09T18:05:11Z", "Whether an update was at work then is not on record."]
    assert computer.read("--as-of", told("20:00:00", 9))[1] == (
        "Changed by hand (commit): bots that ran kept the version from before until they started again.")


def test_a_time_is_refused_in_the_words_of_the_task_list(computer):
    """No zone, before the record, in the future: the same refusals as `task list --as-of`."""
    usual(computer)
    starts = "2026-05-01T10:00:19.000000Z"
    ledger = SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchone=lambda: (starts,)))
    for asked in ("2026-05-02T00:00:00", "yesterday", told("10:00:18"), "2999-01-01T00:00:00Z"):
        with pytest.raises(PastMomentError) as same:
            past_moment(ledger, asked)
        error = computer.ask("--as-of", asked, code=2)
        assert (error["code"], error["message"]) == ("invalid_argument", str(same.value))


@pytest.mark.parametrize("clock, version, during", [
    ("08:59:59", A, None), ("09:01:12", A, True), ("09:12:39", A, True), ("09:12:40", B, True), ("09:28:33", B, True),
    ("09:28:34", B, False)])
def test_a_time_in_the_newest_update_says_so_and_an_older_one_says_that_it_is_not_on_record(computer, clock, version, during):
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("09:12:40", 14), f"merge {B}: Fast-forward"))
    request = computer.record(A, B, started=at("09:01:12", 14), ended=at("09:28:33", 14))
    data = computer.ask("--as-of", told(clock, 14))
    assert data["version"] == version
    assert data["during_update"] == ({"request_id": request, "from": A, "to": B, "started": told("09:01:12", 14),
                                      "ended": told("09:28:33", 14), "result": "finished"} if during else during)
    last = computer.read("--as-of", told(clock, 14))[-1]
    assert last == {None: "Whether an update was at work then is not on record.", False: f"{B}  from 2026-05-14T09:12:40Z",
                    True: "An update was at work then, from 2026-05-14T09:01:12Z to 2026-05-14T09:28:33Z: "
                          "bots that were not back yet ran nothing."}[during]


def test_an_update_that_is_not_finished_and_one_that_changed_only_settings(computer):
    computer.log((NONE, A, at("10:00:00"), "checkout"))
    computer.record(A, B, started=at("09:00:00", 14), phase="quiesce")
    assert computer.ask("--as-of", told("09:30:00", 14))["during_update"]["result"] == "unfinished"
    assert computer.read("--as-of", told("09:30:00", 14)) == [
        f"{A}  from 2026-05-01T10:00:00Z",
        "An update has been at work since 2026-05-14T09:00:00Z and is not finished: bots that are not back yet run nothing."]
    assert "aaaaaaaaa to bbbbbbbbb: since 2026-05-14T09:00:00Z, unfinished." in computer.read()
    computer.record(A, A, started=at("09:00:00", 14), ended=at("09:10:00", 14))
    assert computer.ask("--as-of", told("09:05:00", 14))["during_update"]["result"] == "finished"
    assert "aaaaaaaaa, no change of version: 2026-05-14T09:00:00Z to 2026-05-14T09:10:00Z, finished." in computer.read()


def test_the_updater_keeps_the_times_of_an_update_when_the_next_one_begins(computer):
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("07:44:02", 8), f"merge {B}: Fast-forward"))
    first = computer.record(A, B, started=at("07:31:00", 8), ended=at("07:58:00", 8))
    second = computer.begin(B, C)
    kept, = (computer.state / "ended-updates").iterdir()
    assert kept.name == f"{first}.json" and kept.stat().st_mode & 0o777 == 0o600
    assert json.loads(kept.read_text()) == {"request_id": first, "from": A, "to": B, "started": at("07:31:00", 8),
                                            "ended": at("07:58:00", 8), "result": "finished"}
    assert [(one["request_id"], one["result"]) for one in computer.ask()["updates"]] == [(second, "unfinished"), (first, "finished")]
    # The new one has not stopped a bot yet, so it says nothing about any time and hides no earlier one.
    assert computer.ask("--as-of", told("07:40:00", 8))["during_update"]["request_id"] == first
    assert computer.ask("--as-of", told("12:00:00", 8))["during_update"] is False


def test_each_earlier_update_has_its_own_times(computer):
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("07:44:02", 8), f"merge {B}: Fast-forward"),
                 (B, C, at("09:12:40", 14), f"merge {C}: Fast-forward"))
    first = computer.ended(A, B, at("07:31:00", 8), at("07:58:00", 8))
    settings = computer.ended(B, B, at("12:00:00", 9), at("12:20:00", 9))
    newest = computer.record(B, C, started=at("09:01:12", 14), ended=at("09:28:33", 14))
    assert [one["request_id"] for one in computer.ask()["updates"]] == [newest, settings, first]
    said = computer.read()
    assert said[said.index("Updates, each from its first stop to its end:") + 1:-1] == [
        "bbbbbbbbb to ccccccccc: 2026-05-14T09:01:12Z to 2026-05-14T09:28:33Z, finished.",
        "bbbbbbbbb, no change of version: 2026-05-09T12:00:00Z to 2026-05-09T12:20:00Z, finished.",
        "aaaaaaaaa to bbbbbbbbb: 2026-05-08T07:31:00Z to 2026-05-08T07:58:00Z, finished."]
    for moment, at_work in ((told("07:30:59", 8), None), (told("07:31:00", 8), first), (told("07:58:00", 8), first),
                            (told("07:58:01", 8), False), (told("12:10:00", 9), settings), (told("00:00:00", 14), False),
                            (told("09:05:00", 14), newest), (told("09:28:34", 14), False)):
        during = computer.ask("--as-of", moment)["during_update"]
        assert (during["request_id"] if during else during) == at_work, moment


def test_between_two_updates_whose_versions_do_not_fit_it_is_not_known_whether_one_was_at_work(computer):
    """An older updater keeps no times, so its updates are missing. The next one on record starts from the version they left."""
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("07:44:02", 8), f"merge {B}: Fast-forward"),
                 (B, C, at("12:00:00", 10), f"merge {C}: Fast-forward"), (C, D, at("09:12:40", 14), f"merge {D}: Fast-forward"))
    first = computer.ended(A, B, at("07:31:00", 8), at("07:58:00", 8))
    newest = computer.record(C, D, started=at("09:01:12", 14), ended=at("09:28:33", 14))
    for moment, at_work in ((told("07:40:00", 8), first), (told("08:00:00", 8), None), (told("12:00:00", 10), None),
                            (told("09:01:11", 14), None), (told("09:05:00", 14), newest), (told("09:28:34", 14), False)):
        during = computer.ask("--as-of", moment)["during_update"]
        assert (during["request_id"] if during else during) == at_work, moment
    computer.record(C, D, phase="quiesce")  # one that has not stopped a bot yet shows the hole as well
    assert computer.ask()["unread"] == [] and computer.ask()["updates"][0]["result"] == "unfinished"
    assert computer.ask("--as-of", told("12:00:00", 10))["during_update"] is None


def test_an_update_that_stands_again_after_the_next_one_was_closed_is_listed_once(computer):
    computer.log((NONE, A, at("10:00:00"), "checkout"))
    request = computer.record(A, A, started=at("09:00:00", 14), ended=at("09:10:00", 14))
    computer.ended(A, A, at("09:00:00", 14), at("09:10:00", 14), request)
    assert [one["request_id"] for one in computer.ask()["updates"]] == [request]


@pytest.mark.parametrize("text", ["not json", "[]", "{}", None])
def test_an_earlier_update_that_cannot_be_read_is_named_and_no_time_near_it_counts_as_free(computer, text):
    computer.log((NONE, A, at("10:00:00"), "checkout"))
    first = computer.ended(A, A, at("07:31:00", 8), at("07:58:00", 8))
    broken = computer.state / f"ended-updates/{computer.ended(A, A, 'no time', None)}.json"
    if text is not None:
        broken.write_text(text)
    computer.record(A, A, started=at("09:01:12", 14), ended=at("09:28:33", 14))
    data = computer.ask()
    assert data["unread"] == ["1 of the updates that have ended"] and len(data["updates"]) == 2
    for moment, at_work in ((told("07:40:00", 8), first), (told("08:00:00", 8), None), (told("10:00:00", 14), False)):
        during = computer.ask("--as-of", moment)["during_update"]
        assert (during["request_id"] if during else during) == at_work, moment


def test_a_refused_update_says_that_no_bot_was_stopped_for_it(computer):
    """The updater refuses only a change of a team's mission or projects, and before it stops a bot. So it is not kept with the
    updates that have ended, and the ones before it are found."""
    computer.log((NONE, A, at("10:00:00"), "checkout"))
    earlier = computer.ended(A, A, at("07:31:00", 8), at("07:58:00", 8))
    edit = {"kind": "projects", "fleet": "example", "authority": "operator",
            "change": {"op": "add", "name": "second", "origin": {"local": "/home/example/second.git"}},
            **dict.fromkeys(("snapshot", "source", "proposed", "review"), "1" * 64)}
    computer.record(A, A, mission_refused=True, mission_edit=edit, finalized=False, config_fingerprint=None,
                    config_committed=False, git_complete=False, coverage=None, job_dispatch=None)
    assert computer.ask()["updates"][0]["result"] == "refused"
    assert "aaaaaaaaa, no change of version: refused, no bot was stopped for it." in computer.read()
    assert computer.ask("--as-of", told("07:40:00", 8))["during_update"]["request_id"] == earlier
    assert computer.ask("--as-of", told("12:00:00", 8))["during_update"] is False
    computer.begin(A, B)
    assert [path.stem for path in (computer.state / "ended-updates").iterdir()] == [earlier]


@pytest.mark.parametrize("record", ["not json", '{"schema": 1}', "[]", None])
def test_a_record_of_the_updater_that_cannot_be_read_is_named_and_the_versions_are_still_there(computer, record):
    """Neither does it need the Plane: there is none here, only a broken file in its place."""
    usual(computer)
    (computer.state / "plane").mkdir()
    (computer.state / "plane/plane.db").write_text("no database")
    if record is None:
        (computer.state / "update.json").symlink_to(computer.state / "elsewhere")
    else:
        (computer.state / "update.json").write_text(record)
    computer.close(B, "no time", "reason")
    earlier = computer.ended(A, B, at("07:31:00", 8), at("07:58:00", 8))
    data = computer.ask()
    assert len(data["versions"]) == 4 and [one["request_id"] for one in data["updates"]] == [earlier] and data["closed"] == []
    assert data["unread"] == ["the updater's record of its newest update", "1 of the updates that were closed"]
    assert computer.read()[-1] == ("Could not be read: the updater's record of its newest update; "
                                   "1 of the updates that were closed.")
    assert computer.ask("--as-of", told("20:00:00", 9))["version"] == C
    assert computer.ask("--as-of", told("07:40:00", 8))["during_update"]["request_id"] == earlier
    assert computer.ask("--as-of", told("20:00:00", 9))["during_update"] is None  # the newest one could have been at work


def test_lines_that_git_has_dropped_are_named_and_the_record_starts_at_the_oldest_left(computer):
    computer.log((A, B, at("07:44:02", 8), f"merge {B}: Fast-forward"), (B, C, at("09:00:00", 9), f"merge {C}: Fast-forward"))
    assert computer.ask()["older_version"] == A
    assert computer.read()[-1] == ("This computer's record starts at 2026-05-08T07:44:02.000000Z. "
                                   "Older lines are gone; aaaaaaaaa was there before.")
    assert "starts at 2026-05-08T07:44:02" in computer.ask("--as-of", told("07:44:01", 8), code=2)["message"]


@pytest.mark.parametrize("hole", ["dropped", "broken", "newer"])
def test_a_time_next_to_missing_lines_gets_no_version(computer, hole):
    """A line taken out, a line that cannot be read, or a change after the last line that Git did not write down."""
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("10:00:00", 5), f"merge {B}: Fast-forward"),
                 *([] if hole == "newer" else [(C, D, at("10:00:00", 9), f"merge {D}: Fast-forward")]),
                 now=D)
    if hole == "broken":
        log = computer.source / ".git/logs/HEAD"
        lines = log.read_text().splitlines(True)
        log.write_text("".join([*lines[:2], "half a li\n", *lines[2:]]))
    assert computer.ask("--as-of", told("00:00:00", 3))["version"] == A
    error = computer.ask("--as-of", told("00:00:00", 7), code=4)
    assert error["code"] == "conflict" and "lines are missing in Git's log after 2026-05-05T10:00:00Z" in error["message"]
    assert "  After 2026-05-05T10:00:00Z lines are missing in Git's log: what came between is not on record." in computer.read()
    assert computer.ask()["unread"] == (["1 of the lines in Git's log of the installation"] if hole == "broken" else [])


def test_a_clock_that_went_back_is_named_and_a_time_that_fits_two_versions_gets_none(computer):
    """The log does not say which of the two times is wrong. So a version whose next line is earlier than its own lasts until
    a later line that is not."""
    lines = [(NONE, A, at("10:00:00"), "checkout"), (A, B, at("12:00:00"), f"merge {B}: Fast-forward"),
             (B, C, at("11:00:00"), f"merge {C}: Fast-forward")]

    def refused(clock):
        return "clock of this computer went back" in computer.ask("--as-of", told(clock), code=4)["message"]

    computer.log(*lines)
    assert [one["version"] for one in computer.ask()["versions"]] == [C, B, A], "the order of the lines counts"
    assert ("  The clock of this computer went back here, from 2026-05-01T12:00:00Z to 2026-05-01T11:00:00Z or earlier."
            in computer.read())
    assert computer.ask("--as-of", told("10:30:00"))["version"] == A
    assert refused("11:00:00") and refused("11:30:00") and refused("12:00:00") and refused("12:30:00")
    for later, just_before in (("12:00:00", "11:59:59"), ("13:00:00", "12:59:59")):
        computer.log(*lines, (C, D, at(later), f"merge {D}: Fast-forward"))
        assert refused(just_before) and computer.ask("--as-of", told(later))["version"] == D
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, B, at("09:00:00"), "commit: words"))
    assert refused("10:30:00"), "the first line is one of the two"


def test_a_new_branch_at_the_same_version_is_no_change(computer):
    computer.log((NONE, A, at("10:00:00"), "checkout"), (A, A, at("11:00:00"), "checkout: moving from main to other"))
    assert [one["since"] for one in computer.ask()["versions"]] == [told("10:00:00")]


def test_without_gits_log_there_is_no_answer_and_without_git_only_the_version_now_is_missing(computer):
    assert computer.ask(code=6)["code"] == "unavailable"
    (computer.source / ".git/logs/HEAD").write_text("nothing of use\n")
    assert "has no line that can be read" in computer.ask(code=6)["message"]
    usual(computer)
    computer.now = None
    data = computer.ask()
    assert data["version_now"] is None and data["unread"] == ["the version that is there now"] and len(data["versions"]) == 4


def test_it_belongs_to_an_installation_and_to_no_team(computer):
    usual(computer)
    computer.capsys.readouterr()
    assert main(["--root", str(computer.data), "--fleet", "example", "host", "update", "history"]) == 2
    computer.monkeypatch.delenv("CLAUDLOBBY_INSTALLATION")
    assert "not from an installation" in computer.ask(code=4)["message"]


@pytest.mark.parametrize("before", [(), ("--json",), ("--root", "/somewhere")])
def test_the_launcher_runs_it_with_the_application_and_not_with_the_updater(before):
    route = installations._update_route
    assert route([*before, "host", "update", "history", "--as-of", told("10:00:00")]) is None
    assert route([*before, "host", "update", "status"]) == "host"


def test_it_reads_a_real_checkout_and_writes_nothing_into_the_installation(computer):
    """Git's own lines, for the steps of the installer, the updater and somebody at the keyboard. The index is out of date,
    so that a Git command that refreshes it would show, and a lock lies there that such a command would trip over."""
    computer.monkeypatch.setattr(update_history, "checkout_revision", installations.checkout_revision)
    source, clock = computer.source, iter(range(at("10:00:00"), at("23:00:00"), 3600))
    env = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "HOME": str(computer.app)}
    for party in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{party}_NAME": "Somebody Else", f"GIT_{party}_EMAIL": "somebody@example.com"}

    def git(where, *words):
        when = f"{next(clock)} +0000"
        done = subprocess.run(["git", "-C", str(where), *words], env={**env, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when},
                              capture_output=True, text=True, check=True, timeout=60)
        return done.stdout.strip()

    origin = computer.app.parent / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    versions = []
    for text in ("one", "two"):
        (origin / "file").write_text(text)
        git(origin, "add", "file")
        git(origin, "commit", "-q", "-m", text)
        versions.append(git(origin, "rev-parse", "HEAD"))
    first, second = versions
    (source / ".git/logs").rmdir()
    git(source, "init", "-q")
    git(source, "fetch", "-q", str(origin), "main")
    git(source, "checkout", "-q", "--detach", first)
    git(source, "merge", "-q", "--ff-only", "--no-edit", "--no-stat", second)
    git(source, "reset", "-q", "--hard", first)
    os.utime(source / "file", (1, 1))
    (source / ".git/index.lock").touch()

    def everything():
        return {str(path): (path.lstat().st_mtime_ns, path.lstat().st_size, path.read_bytes() if path.is_file() else None)
                for path in sorted(computer.app.rglob("*"))}

    started, run = [], subprocess.run
    computer.monkeypatch.setattr(subprocess, "run", lambda command, **options: (started.append(command), run(command, **options))[1])
    before = everything()
    data = computer.ask()
    computer.ask("--as-of", data["versions"][-1]["since"])
    assert everything() == before
    assert {command[command.index("-C") + 2] for command in started} == {"rev-parse"}, "the only Git command"
    assert [(one["version"], one["by"], one["action"]) for one in data["versions"]] == [
        (first, "hand", "reset"), (second, "update", None), (first, "install", None)]
    assert data["version_now"] == first and data["unread"] == []
