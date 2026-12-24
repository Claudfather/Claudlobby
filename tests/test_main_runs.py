"""Main's Linux runs start one after another, at most one an hour, and each commit says what was tested.

`Hub` stands in for GitHub: it keeps main, its runs and its statuses, and lets a merge
land before any single call that a look makes. Looks run one at a time and none is
dropped, as main-tests.yml's concurrency asks of GitHub (tests/test_ci_lanes.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from tests import main_runs


def _run(number, sha, conclusion="success", event="workflow_dispatch", created="2026-12-24T00:00:00Z"):
    return {"run_started_at": created, "id": number, "head_sha": sha, "event": event, "html_url": f"run/{number}",
            "status": "completed" if conclusion else "in_progress", "conclusion": conclusion, "run_attempt": 1}


def _nightly(created, commit="c", kind="nightly"):
    return {"display_title": f"{kind} tests of {commit}", "created_at": created}


class Hub:
    """`real` are the runs as they are, `listed` as GitHub's list has them, which is later."""

    LAG = 2  # calls until a run has ended after its last job asked for a look
    LIST_LAG = 5  # calls until the list has what became of a run

    def __init__(self, merges=(), results=()):
        self.main, self.real, self.listed = ["c0"], [], []
        self.painted = {"c0": ("pending", "", "")}  # not the first commit ever looked at
        self.merges, self.results = sorted(merges), list(results)
        self.looks, self.calls, self.later, self.asked = [None], 0, [], set()
        self.nightlies, self.time = [], datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
        self.began = []  # when each run started
        self.nightlies.append(_nightly("2026-12-23T03:10:00Z"))  # last night's

    def _call(self):
        self.calls += 1
        while self.merges and self.merges[0] < self.calls:
            self.merges.pop(0)
            self.merge()
        for at, change in [entry for entry in self.later if entry[0] < self.calls]:
            self.later.remove((at, change))
            change()

    def merge(self):
        self.main.insert(0, f"c{len(self.main)}")
        self.looks.append(None)

    def wait(self):
        self._call()
        assert self.calls < 500, "it waits for ever"

    def wait_until(self, moment):
        """Main can move and runs can start or end meanwhile. It takes longer than GitHub's list needs."""
        for _ in range(2 * self.LIST_LAG):
            self._call()
        assert timedelta() < moment - self.time <= main_runs.PART
        self.time = moment

    def run(self, number):
        self._call()
        return dict(next(run for run in self.real if run["id"] == number))

    def runs(self):
        self._call()
        return [dict(run) for run in self.listed]

    def commits(self):
        self._call()
        return list(self.main)

    def statuses(self, commits):
        self._call()
        return {sha: self.painted[sha] for sha in commits if sha in self.painted}

    def set_status(self, sha, *status):
        self._call()
        self.painted[sha] = status

    def now(self):
        return self.time

    def release_runs(self):
        self._call()
        return [dict(run) for run in self.nightlies]

    def start_nightly(self, commit):
        self._call()
        run = _nightly(self.time.strftime("%Y-%m-%dT%H:%M:%SZ"), commit)
        self.later.append((self.calls + self.LIST_LAG, lambda: self.nightlies.append(run)))

    def start(self):
        self._call()
        assert all(run["status"] == "completed" for run in self.real), "two runs at once"
        assert self.main[0] not in {run["head_sha"] for run in self.real}, "tested twice"
        assert all(self.time >= began + main_runs.APART for began in self.began), "two runs within an hour"
        self.by_hand()

    def by_hand(self):
        self.began.append(self.time)
        run = _run(len(self.real) + 1, self.main[0], None, created=self.time.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.real.append(run)
        self.later.append((self.calls + self.LIST_LAG, lambda: self.listed.append(dict(run))))

    def end(self, run, result="success"):
        """The run's last job asks for a look. The run ends a little later, and the list
        shows that later still."""
        def ended():
            run.update(status="completed", conclusion=result)
            self.later.append((self.calls + self.LIST_LAG, shown))

        def shown():
            next(entry for entry in self.listed if entry["id"] == run["id"]).update(run)

        self.later.append((self.calls + self.LAG, ended))
        self.looks.append(run["id"])
        self.asked.add(run["id"])

    def play(self):
        """Every look that is asked for, and every run to its end, until nothing is left to do."""
        while True:
            while self.looks:
                main_runs.look(self, self.looks.pop(0))
            going = [run for run in self.real if run["status"] != "completed"]
            if not going:
                return
            run, = going
            if run["id"] in self.asked:  # its last job asks once: nobody looks when it ends after all
                self.wait()
            else:
                self.end(run, self.results.pop(0) if self.results else "success")

    def colours(self):
        return {sha: status[0] for sha, status in self.painted.items()}


def _calls(lag):
    hub = Hub()
    hub.LAG = lag
    hub.play()
    return hub.calls


@pytest.mark.parametrize("lag", [2, 20], ids=["ends at once", "ends slowly"])
@pytest.mark.parametrize("gap", [0, 1, 2, 5])
def test_a_merge_at_any_moment_leaves_one_run_at_a_time_and_none_missing(gap, lag):
    """Two merges, `gap` calls apart, at every moment of a run's start and end. `Hub.start`
    refuses a second run beside one that is going or waiting, which GitHub would cancel."""
    for at in range(_calls(lag) + 1):
        hub = Hub(merges=[at, at + gap])
        hub.LAG = lag
        hub.play()
        # A merge after the last look is a look of its own.
        while hub.merges:
            hub.merges.pop()
            hub.merge()
            hub.play()
        assert len(hub.main) == 3
        assert hub.main[0] in {run["head_sha"] for run in hub.real}, at
        assert hub.colours() == dict.fromkeys(hub.main, "success"), at


def test_the_moments_tried_include_one_while_the_last_job_ends():
    """The race that matters: a merge after the run's last job asked for a look, before the
    run has ended. Its own look sees a run going, or the ending one's look sees the merge."""
    hub = Hub()
    main_runs.look(hub)
    run, = hub.real
    hub.looks = []
    hub.merge()
    hub.LAG = 20  # still going when the merge's look has done its work
    hub.end(run)
    main_runs.look(hub, hub.looks.pop(0))  # the merge's look comes first and sees the run going
    assert len(hub.real) == 1 and hub.colours() == {"c0": "pending", "c1": "pending"}
    main_runs.look(hub, hub.looks.pop(0))
    assert [run["head_sha"] for run in hub.real] == ["c0", "c1"]


def _after_a_run():
    """A hub whose first run has ended, 20 minutes after its start, and whose end's look is still to come."""
    hub = Hub()
    main_runs.look(hub)
    hub.end(hub.real[0])
    hub.time += timedelta(minutes=20)
    return hub


def _during_the_wait(hub, events):
    """Let each of these happen in the wait's part of that number, from 1. The list has the parts."""
    wait, waits = hub.wait_until, []

    def waiting(moment):
        waits.append(moment)
        events.get(len(waits), lambda: None)()
        wait(moment)

    hub.wait_until = waiting
    return waits


def test_the_last_merge_of_a_burst_gets_its_run_when_the_hour_is_up():
    hub = _after_a_run()
    began = hub.time - timedelta(minutes=20)
    hub.merge()
    hub.merge()
    hub.looks = hub.looks[:1]  # the run's end alone looks: no merge follows, and no timer
    hub.play()
    assert [run["head_sha"] for run in hub.real] == ["c0", "c2"] and hub.began == [began, began + main_runs.APART]
    assert hub.colours() == dict.fromkeys(["c0", "c1", "c2"], "success")


def test_a_merge_during_the_wait_is_in_the_run_that_follows():
    hub = _after_a_run()
    hub.merge()
    hub.looks = [1]
    waits = _during_the_wait(hub, {3: hub.merge})
    hub.play()
    assert [run["head_sha"] for run in hub.real] == ["c0", "c2"] and len(waits) == 8  # 40 minutes in parts


def test_nothing_else_waits_for_the_hour():
    """The ended run's result, a nightly that falls due and the result of a run started by hand."""
    hub = _after_a_run()
    hub.merge()
    hub.looks = []
    seen = []
    _during_the_wait(hub, {n: lambda: seen.append((dict(hub.colours()), len(hub.nightlies))) for n in range(1, 30)})
    hub.time = datetime(2026, 12, 24, 2, 40, tzinfo=timezone.utc)
    hub.real[0]["run_started_at"] = "2026-12-24T02:20:00Z"
    hub.began = [datetime(2026, 12, 24, 2, 20, tzinfo=timezone.utc)]
    main_runs.look(hub, 1)
    assert seen[1] == ({"c0": "success", "c1": "pending"}, 1)  # 02:45
    assert seen[-1][1] == 2  # before the run at 03:20
    assert hub.began[-1] == datetime(2026, 12, 24, 3, 20, tzinfo=timezone.utc)


def test_a_run_started_by_hand_during_the_wait_is_not_joined_by_another():
    """It starts at once, whatever the hour says, and the look that waited starts none beside it."""
    hub = _after_a_run()
    hub.merge()
    waits = _during_the_wait(hub, {2: hub.by_hand})
    main_runs.look(hub, 1)
    assert [run["head_sha"] for run in hub.real] == ["c0", "c1"] and len(waits) == 2


def test_the_hour_counts_from_a_run_by_hand_that_ended_during_the_wait():
    hub = _after_a_run()
    began = hub.began[0]
    hub.merge()

    def ended_by_hand():
        hub.by_hand()
        for runs in (hub.real, hub.listed):
            runs[1:] = [_run(2, "c1", created=hub.time.strftime("%Y-%m-%dT%H:%M:%SZ"))]
        hub.merge()

    _during_the_wait(hub, {2: ended_by_hand})
    main_runs.look(hub, 1)
    assert [run["head_sha"] for run in hub.real] == ["c0", "c1", "c2"]
    assert [at - began for at in hub.began] == [timedelta(), timedelta(minutes=25), timedelta(minutes=85)]


def test_a_re_run_counts_towards_the_hour():
    began = "2026-12-24T01:00:00Z"
    assert main_runs.next_start([_run(1, "a", created=began)]) == datetime(2026, 12, 24, 2, tzinfo=timezone.utc)
    assert main_runs.next_start([]) < datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_an_answer_that_fails_after_the_wait_does_not_lose_the_run():
    hub = _after_a_run()
    hub.merge()
    commits, failing = hub.commits, []
    _during_the_wait(hub, {8: lambda: failing.extend([1, 1, 1])})
    hub.commits = lambda: (failing.pop(), _error()) if failing else commits()
    main_runs.look(hub, 1)
    assert [run["head_sha"] for run in hub.real] == ["c0", "c1"] and not failing


def test_a_status_that_cannot_be_written_does_not_end_the_wait():
    hub = _after_a_run()
    hub.merge()
    hub.set_status = lambda *_: _error()
    with pytest.raises(subprocess.CalledProcessError):
        main_runs.look(hub, 1)
    assert [run["head_sha"] for run in hub.real] == ["c0", "c1"]


def test_the_wait_fits_in_the_jobs_time_limit():
    job, = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/main-tests.yml").read_text())["jobs"].values()
    assert job["timeout-minutes"] >= 2 * main_runs.APART.total_seconds() / 60 + 15


def _error():
    raise subprocess.CalledProcessError(1, "gh")


def test_a_status_that_cannot_be_written_keeps_no_run_from_starting():
    hub = Hub()
    hub.set_status = lambda *_: _error()
    with pytest.raises(subprocess.CalledProcessError):
        main_runs.look(hub)
    assert [run["head_sha"] for run in hub.real] == ["c0"]


@pytest.mark.parametrize("worked", [True, False], ids=["it had worked", "it had not"])
def test_a_start_that_answers_with_an_error_starts_one_run(worked):
    hub, start, answers = Hub(), Hub.start, [_error]

    def failing():
        if worked or not answers:
            start(hub)
        if answers:
            answers.pop()()

    hub.start = failing
    hub.play()  # Hub.start refuses a second run for the commit
    assert len(hub.real) == 1 and hub.colours() == {"c0": "success"}


def test_a_look_does_not_wait_for_a_re_run():
    hub = Hub()
    main_runs.look(hub)
    run, = hub.real
    hub.later.append((hub.calls + 3, lambda: run.update(run_attempt=2)))
    main_runs.look(hub, run["id"])
    assert len(hub.real) == 1 and hub.colours() == {"c0": "pending"}


def test_a_read_is_tried_again_and_a_start_is_not(monkeypatch):
    calls = []

    def gh(command, **_):
        calls.append(command)
        if len(calls) == 1:
            _error()
        return subprocess.CompletedProcess(command, 0, stdout='{"id": 7}')

    monkeypatch.setattr(main_runs.subprocess, "run", gh)
    monkeypatch.setattr(main_runs.time, "sleep", lambda _: None)
    assert main_runs.GitHub("owner/name").run(7) == {"id": 7} and len(calls) == 2
    calls.clear()
    with pytest.raises(subprocess.CalledProcessError):
        main_runs.GitHub("owner/name").start()
    assert len(calls) == 1


@pytest.mark.parametrize("result", ["failure", "cancelled", "timed_out"])
def test_a_run_that_did_not_pass_is_not_started_again(result):
    hub = Hub(results=[result])
    hub.play()
    assert len(hub.real) == 1 and hub.colours() == {"c0": "failure"}
    hub.looks = [None]  # the timer
    hub.play()
    assert len(hub.real) == 1
    hub.merge()  # and it does not hold up the next commit
    hub.play()
    assert hub.colours() == {"c0": "failure", "c1": "success"}


def _colours(commits, runs, before=None):
    return main_runs.wanted(commits, before or {}, runs)


def test_a_green_run_covers_the_commits_before_it_and_a_red_one_covers_none():
    commits = ["e", "d", "c", "b", "a"]
    first = [_run(1, "a"), _run(2, "c", "failure")]
    before = _colours(commits, first)
    assert {sha: status[0] for sha, status in before.items()} == {"c": "failure", "b": "pending", "a": "success",
                                                                "d": "pending", "e": "pending"}
    after = _colours(commits, [*first, _run(3, "e")], before)
    assert after["d"] == after["b"] == ("success", "Covered by the Linux run of e.", "run/3")
    assert after["c"] == before["c"] and after["a"] == before["a"]  # each keeps its own run's result


def test_the_status_follows_a_re_run():
    commits = ["c", "b", "a"]
    red = [_run(1, "a"), _run(2, "c", "failure")]
    before = _colours(commits, red)
    going = _colours(commits, [red[0], _run(2, "c", None)], before)
    assert (going["c"][0], going["b"][0]) == ("pending", "pending")
    green = _colours(commits, [red[0], _run(2, "c")], going)
    assert (green["c"][0], green["b"][0]) == ("success", "success")
    again = _colours(commits, red, green)
    assert (again["c"][0], again["b"][0]) == ("failure", "pending")


def test_a_commit_that_was_cut_off_says_so():
    state, text, _ = _colours(["a"], [_run(1, "a", "cancelled")])["a"]
    assert state == "failure" and "time limit" in text


def test_commits_from_before_the_first_status_get_none_and_old_results_stay():
    assert set(_colours(["b", "a"], [])) == {"b"}
    old = {"a": ("failure", "The Linux run of this commit failed.", "run/older-than-listed")}
    assert _colours(["b", "a"], [], old)["a"] == old["a"]


def test_a_push_run_from_before_the_change_is_waited_for_and_judges_nothing():
    going = _run(1, "a", None, event="push")
    assert not main_runs.due(["b", "a"], [going])
    ended = _run(1, "a", "cancelled", event="push")
    assert main_runs.due(["a"], [ended])
    assert _colours(["a"], [ended])["a"][0] == "pending"


def test_what_is_sent_to_github(monkeypatch):
    sent, sha = [], "a" * 40

    def gh(command, input=None, **_):
        sent.append((command, json.loads(input) if input else None))
        answer = {"workflow_runs": []}
        if "graphql" in command:
            answer = {"data": {"repository": {"c0": {"status": {"context": {
                "state": "PENDING", "description": "x", "targetUrl": None}}}, "c1": {"status": None}, "c2": None}}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(answer))

    monkeypatch.setattr(main_runs.subprocess, "run", gh)
    monkeypatch.setattr(main_runs.time, "sleep", lambda _: None)
    hub = main_runs.GitHub("owner/name")
    assert hub.runs() == []
    assert all("branch=main" in command[2] and "/test.yml/" in command[2] for command, _ in sent)
    assert hub.statuses([sha, "b" * 40, "c" * 40]) == {sha: ("pending", "x", "")}
    hub.start()
    assert sent[-1][0][2].endswith("/workflows/test.yml/dispatches") and sent[-1][1] == {"ref": "main"}
    hub.set_status(sha, "success", "text", "run/1")
    assert sent[-1][0][2] == f"repos/owner/name/statuses/{sha}"
    assert sent[-1][1] == {"state": "success", "description": "text", "context": "linux tests on main",
                           "target_url": "run/1"}
    assert all(len(status[1]) <= 140 for status in (
        _colours(["a" * 40, "b"], [_run(1, "a" * 40)], {"b": ("pending", "", "")}).values()))


# --- the nightly ---------------------------------------------------------------------------------

@pytest.mark.parametrize("now,runs,due", [
    ("2026-12-24T02:59:00Z", [("2026-12-23T03:10:00Z", "nightly")], False),
    ("2026-12-24T03:00:00Z", [("2026-12-23T03:10:00Z", "nightly")], True),
    ("2026-12-24T03:00:00Z", [("2026-12-23T03:10:00Z", "nightly"), ("2026-12-24T03:00:00Z", "nightly")], False),
    ("2026-12-24T13:00:00Z", [("2026-12-23T03:10:00Z", "nightly")], True),  # nothing looked in the dark
    ("2026-12-24T13:00:00Z", [("2026-12-24T04:00:00Z", "release")], True),
    ("2026-12-24T01:00:00Z", [("2026-12-22T12:00:00Z", "nightly")], True),  # the night before had none at all
    ("2026-12-24T01:00:00Z", [], True),
], ids=["evening", "night", "it-has-started", "morning", "a-release-run-is-none", "a-night-without", "the-first"])
def test_a_nightly_is_due_once_a_night(now, runs, due):
    now = datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert main_runs.nightly_due(now, [_nightly(created, kind=kind) for created, kind in runs]) is due


def test_the_looks_of_a_night_start_one_nightly_on_the_newest_commit():
    hub = Hub()
    hub.play()
    assert len(hub.nightlies) == 1  # it is evening
    hub.merge()
    hub.time += timedelta(hours=2)
    hub.looks *= 3  # GitHub lists a new run only some calls after its start
    hub.play()
    assert [run["display_title"] for run in hub.nightlies[1:]] == ["nightly tests of c1"]
    hub.time += timedelta(days=1)
    hub.looks = [None]
    hub.play()  # nothing was merged, and the night still has its run
    assert [run["display_title"] for run in hub.nightlies[2:]] == ["nightly tests of c1"]


def test_a_nightly_that_cannot_be_started_keeps_no_run_and_no_status_back():
    hub, start = Hub(), Hub.start_nightly
    hub.time += timedelta(hours=2)
    hub.start_nightly = lambda _commit: _error()
    with pytest.raises(subprocess.CalledProcessError):  # the look is red, so somebody can see it
        main_runs.look(hub)
    assert len(hub.real) == 1 and hub.colours() == {"c0": "pending"}
    hub.start_nightly = lambda commit: start(hub, commit)
    main_runs.look(hub)
    assert len(hub.nightlies) == 2


def test_what_starts_a_nightly_on_github(monkeypatch):
    sent = []

    def gh(command, input=None, **_):
        sent.append((command[2], json.loads(input) if input else None))
        return subprocess.CompletedProcess(command, 0, stdout='{"workflow_runs": []}')

    monkeypatch.setattr(main_runs.subprocess, "run", gh)
    hub = main_runs.GitHub("owner/name")
    assert hub.release_runs() == []
    hub.start_nightly("a" * 40)
    assert "/workflows/release-tests.yml/runs" in sent[0][0]
    assert sent[1] == ("repos/owner/name/actions/workflows/release-tests.yml/dispatches",
                       {"ref": "main", "inputs": {"commit": "a" * 40, "nightly": "true"}})
