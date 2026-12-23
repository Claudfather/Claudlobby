"""Main's full runs start one after another, and each commit says what was tested.

`Hub` stands in for GitHub: it keeps main, its runs and its statuses, and lets a merge
land before any single call that a look makes. Looks run one at a time and none is
dropped, as main-tests.yml's concurrency asks of GitHub (tests/test_ci_lanes.py)."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests import main_runs


def _run(number, sha, conclusion="success", event="workflow_dispatch"):
    return {"id": number, "head_sha": sha, "event": event, "html_url": f"run/{number}",
            "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}


class Hub:
    LAG = 2  # calls until GitHub lists a new run, or shows that one has ended

    def __init__(self, merges=(), results=()):
        self.main, self.listed = ["c0"], []
        self.painted = {"c0": ("pending", "", "")}  # not the first commit ever looked at
        self.merges, self.results = sorted(merges), list(results)
        self.looks, self.calls, self.later = [None], 0, []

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

    def run(self, number):
        self._call()
        return dict(next(run for run in self.listed if run["id"] == number))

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

    def start(self):
        self._call()
        assert not self.later and all(run["status"] == "completed" for run in self.listed), "two runs at once"
        assert self.main[0] not in {run["head_sha"] for run in self.listed}, "tested twice"
        run = _run(len(self.listed) + 1, self.main[0], None)
        self.later.append((self.calls + self.LAG, lambda: self.listed.append(run)))

    def play(self):
        """Every look that is asked for, and every run to its end, until nothing is left to do."""
        while True:
            while self.looks:
                main_runs.look(self, self.looks.pop(0))
            going = [run for run in self.listed if run["status"] != "completed"]
            if not going:
                return
            # The run's last job asks for a look and ends; GitHub shows the run's end a little later.
            run, = going
            result = self.results.pop(0) if self.results else "success"
            self.later.append((self.calls + self.LAG,
                               lambda: run.update(status="completed", conclusion=result)))
            self.looks.append(run["id"])

    def colours(self):
        return {sha: status[0] for sha, status in self.painted.items()}


def _calls():
    hub = Hub()
    hub.play()
    return hub.calls


@pytest.mark.parametrize("gap", [0, 1, 2, 5])
def test_a_merge_at_any_moment_leaves_one_run_at_a_time_and_none_missing(gap):
    """Two merges, `gap` calls apart, at every moment of a run's start and end. `Hub.start`
    refuses a second run beside one that is going or waiting, which GitHub would cancel."""
    for at in range(_calls() + 1):
        hub = Hub(merges=[at, at + gap])
        hub.play()
        # A merge after the last look is a look of its own.
        while hub.merges:
            hub.merges.pop()
            hub.merge()
            hub.play()
        assert len(hub.main) == 3
        assert hub.main[0] in {run["head_sha"] for run in hub.listed}, at
        assert hub.colours() == dict.fromkeys(hub.main, "success"), at


def test_the_moments_tried_include_one_while_the_last_job_ends():
    """The race that matters: a merge after the run's last job asked for a look, before the
    run has ended. Its own look sees a run going, or the ending one's look sees the merge."""
    hub = Hub()
    main_runs.look(hub)
    run, = hub.listed
    hub.merge()
    hub.looks = [None, run["id"]]
    main_runs.look(hub, hub.looks.pop(0))  # the merge's look comes first and sees the run going
    assert len(hub.listed) == 1 and hub.colours() == {"c0": "pending", "c1": "pending"}
    hub.later.append((hub.calls + hub.LAG, lambda: run.update(status="completed", conclusion="success")))
    main_runs.look(hub, hub.looks.pop(0))
    assert [run["head_sha"] for run in hub.listed] == ["c0", "c1"]


@pytest.mark.parametrize("result", ["failure", "cancelled", "timed_out"])
def test_a_run_that_did_not_pass_is_not_started_again(result):
    hub = Hub(results=[result])
    hub.play()
    assert len(hub.listed) == 1 and hub.colours() == {"c0": "failure"}
    hub.looks = [None]  # the timer
    hub.play()
    assert len(hub.listed) == 1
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
    assert after["d"] == after["b"] == ("success", "Covered by the full run of e.", "run/3")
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
    old = {"a": ("failure", "The full run of this commit failed.", "run/older-than-listed")}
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
    hub = main_runs.GitHub("owner/name")
    assert hub.runs() == []
    assert all("branch=main" in command[2] and "/test.yml/" in command[2] for command, _ in sent)
    assert hub.statuses([sha, "b" * 40, "c" * 40]) == {sha: ("pending", "x", "")}
    hub.start()
    assert sent[-1][0][2].endswith("/workflows/test.yml/dispatches") and sent[-1][1] == {"ref": "main"}
    hub.set_status(sha, "success", "text", "run/1")
    assert sent[-1][0][2] == f"repos/owner/name/statuses/{sha}"
    assert sent[-1][1] == {"state": "success", "description": "text", "context": "full tests on main",
                           "target_url": "run/1"}
    assert all(len(status[1]) <= 140 for status in (
        _colours(["a" * 40, "b"], [_run(1, "a" * 40)], {"b": ("pending", "", "")}).values()))
