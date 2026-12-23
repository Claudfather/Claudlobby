"""A release run tests one exact commit of main, and `release tests` says what came of it."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from tests import ci_shards, main_runs, release_runs
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parents[1]
RELEASE = yaml.safe_load((REPO / ".github/workflows/release-tests.yml").read_text())
TESTS = yaml.safe_load((REPO / ".github/workflows/test.yml").read_text())
SHA, OTHER = "a" * 40, "b" * 40
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
OWN = 50


def _status(state, created="2026-12-24T01:00:00Z"):
    return {"state": state, "created_at": created, "target_url": "run/old"}


class Hub:
    def __init__(self, status=None, runs=(), main=(SHA,), parts=True):
        self.status, self.runs, self.main, self.parts = status, list(runs), main, parts
        self.written, self.issues = [], []

    def on_main(self, commit):
        return commit in self.main

    def has_these_parts(self, _commit):
        return self.parts

    def release_runs(self):
        return [self._run(OWN, SHA), *self.runs]

    @staticmethod
    def _run(number, commit, status="in_progress", kind="release"):
        return {"id": number, "display_title": f"{kind} tests of {commit}", "status": status, "html_url": f"run/{number}"}

    def release_status(self, _commit):
        return self.status

    def set_status(self, *status):
        self.written.append(status)

    def report(self, body):
        self.issues.append(body)


def _check(hub, commit=SHA, nightly=False):
    return release_runs.check(hub, commit, nightly, OWN, "run/50", NOW)


# --- before the tests ----------------------------------------------------------------------------

@pytest.mark.parametrize("commit,hub,said", [
    ("a" * 12, Hub(main=("a" * 12,)), "full 40-character"),
    ("main", Hub(main=("main",)), "full 40-character"),
    ("A" * 40, Hub(main=("A" * 40,)), "full 40-character"),
    (f"{SHA}\n", Hub(main=(f"{SHA}\n",)), "full 40-character"),
    (OTHER, Hub(), "not one of main's own commits"),
    (SHA, Hub(parts=False), "before main's tests ran in today's parts"),
], ids=["short", "a-branch", "capitals", "a-line-end", "not-on-main", "too-old"])
def test_a_commit_that_cannot_be_tested_is_refused_and_gets_no_status(commit, hub, said):
    with pytest.raises(release_runs.Refused, match=said):
        _check(hub, commit)
    assert hub.written == []


def test_the_first_run_of_a_commit_is_pending_with_its_link():
    hub = Hub()
    assert _check(hub) is True
    (status,) = hub.written
    assert (status[0], status[1], status[3], status[4]) == (SHA, "pending", "run/50", "release tests")


@pytest.mark.parametrize("state,nightly,created,runs", [
    ("success", False, "2026-12-01T00:00:00Z", False),
    ("success", True, "2026-12-24T00:00:01Z", False),  # under twelve hours ago
    ("success", True, "2026-12-24T00:00:00Z", True),
    ("failure", False, "2026-12-24T11:00:00Z", True),
    ("failure", True, "2026-12-24T11:00:00Z", True),
    ("pending", False, "2026-12-24T11:00:00Z", True),  # its run died without a word
])
def test_a_commit_with_a_result_keeps_it_while_it_is_tested_again(state, nightly, created, runs):
    hub = Hub(_status(state, created))
    assert _check(hub, nightly=nightly) is runs
    assert hub.written == []


@pytest.mark.parametrize("other,runs", [
    (Hub._run(OWN - 1, SHA), False),
    (Hub._run(OWN - 1, SHA, "queued", kind="nightly"), False),
    (Hub._run(OWN + 1, SHA), True),  # that one looks later and gives way
    (Hub._run(OWN - 1, SHA, "completed"), True),
    (Hub._run(OWN - 1, OTHER), True),
], ids=["going", "waiting", "a-later-one", "ended", "another-commit"])
def test_a_commit_whose_run_is_going_gets_no_second_one(other, runs):
    hub = Hub(runs=[other])
    assert _check(hub) is runs
    assert bool(hub.written) is runs


# --- after the tests -----------------------------------------------------------------------------

@pytest.mark.parametrize("passed,how,nightly,state,issue", [
    (True, "success", False, "success", False),
    (True, "success", True, "success", False),
    (False, "failure", False, "failure", False),  # started by hand: seen on the commit only
    (False, "failure", True, "failure", True),
    (False, "cancelled", True, "failure", True),
    (False, "success", True, "failure", True),  # a part was skipped, and nothing failed
    (False, "skipped", False, "failure", False),
])
def test_only_a_complete_green_run_is_green_and_only_a_red_nightly_writes_an_issue(passed, how, nightly, state, issue):
    hub = Hub(_status("success"))
    release_runs.result(hub, SHA, nightly, passed, how, "run/50")
    ((sha, written, text, link, context),) = hub.written
    assert (sha, written, link, context) == (SHA, state, "run/50", "release tests")
    assert ("cut off or stopped" in text) is (how == "cancelled") and len(text) <= 140
    assert len(hub.issues) == issue and all(SHA in body and "run/50" in body for body in hub.issues)


# --- what GitHub is asked --------------------------------------------------------------------------

def test_only_the_workflows_own_newest_status_counts(monkeypatch):
    def status(context, login, state):
        return {"context": context, "creator": {"login": login}, "state": state}

    bot = "github-actions[bot]"
    written = [status("linux tests on main", bot, "success"), status("release tests", "somebody", "success"),
               {**status("release tests", "", "success"), "creator": None},
               status("release tests", bot, "failure"), status("release tests", bot, "success")]
    monkeypatch.setattr(main_runs.subprocess, "run", lambda command, **_: subprocess.CompletedProcess(
        command, 0, stdout=json.dumps(written)))
    assert release_runs.Hub("owner/name").release_status(SHA)["state"] == "failure"


def test_only_mains_own_commits_with_todays_parts_are_taken(tmp_path, monkeypatch):
    env = constructed_env(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="CI", GIT_AUTHOR_EMAIL="ci@example.invalid",
                          GIT_COMMITTER_NAME="CI", GIT_COMMITTER_EMAIL="ci@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], env=env, text=True).strip()

    git("init", "-q", "-b", "main"); git("commit", "-qm", "before the parts", "--allow-empty"); old = git("rev-parse", "HEAD")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/ci_shards.py").write_text((REPO / "tests/ci_shards.py").read_text())
    git("checkout", "-qb", "topic"); git("add", "-A"); git("commit", "-qm", "topic"); topic = git("rev-parse", "HEAD")
    git("checkout", "-q", "main"); git("merge", "-q", "--no-ff", "-m", "merge", "topic"); merge = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", "main")
    monkeypatch.chdir(tmp_path)
    hub = release_runs.Hub("owner/name")
    assert [hub.on_main(sha) for sha in (old, topic, merge, OTHER)] == [True, False, True, False]
    assert [hub.has_these_parts(sha) for sha in (old, merge)] == [False, True]
    assert "pytest" in ci_shards.SKIP_CEILINGS  # what the older helpers lack


@pytest.mark.parametrize("open_issues,command", [([], "create"), ([{"number": 7}], "comment")])
def test_a_red_nightly_opens_one_issue_and_comments_on_it_after(monkeypatch, open_issues, command):
    sent = []

    def gh(argv, **_):
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(open_issues))

    monkeypatch.setattr(main_runs.subprocess, "run", gh)
    release_runs.Hub("owner/name").report("text")
    assert sent[-1][:3] == ["gh", "issue", command] and sent[-1][-2:] == ["--body", "text"]
    assert all("nightly-macos" in argv for argv in sent[:2])


# --- the workflow --------------------------------------------------------------------------------

def test_a_release_run_is_started_by_hand_or_by_mains_looks_and_tests_the_commit():
    assert set(RELEASE[True]) == {"workflow_dispatch"}  # YAML reads `on` as true
    inputs = RELEASE[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"commit", "nightly"} and inputs["commit"]["required"] is True
    # decide() finds a commit's runs by this name, and main_runs.nightly_due the nightlies.
    assert RELEASE["run-name"] == "${{ inputs.nightly && 'nightly' || 'release' }} tests of ${{ inputs.commit }}"
    jobs = RELEASE["jobs"]
    assert set(jobs) == {"check", "tests", "result"}
    assert jobs["check"]["if"] == "github.ref == 'refs/heads/main'"
    assert jobs["check"]["concurrency"] == {"group": "release-tests-check", "queue": "max"}
    assert jobs["tests"]["uses"] == "./.github/workflows/test.yml"
    assert jobs["tests"]["with"] == {"commit": "${{ inputs.commit }}"}
    assert jobs["tests"]["if"] == "needs.check.outputs.run == 'true'"
    assert jobs["result"]["if"] == "always() && needs.check.outputs.run == 'true'"
    assert jobs["result"]["needs"] == ["check", "tests"]
    for job, command in (("check", "check"), ("result", "result")):
        assert jobs[job]["steps"][0]["with"]["ref"] == "main"  # the rules are main's, whatever is tested
        assert jobs[job]["steps"][-1]["run"] == f"python3 tests/release_runs.py {command}"
    assert jobs["result"]["steps"][-1]["env"]["PASSED"] == "${{ needs.tests.outputs.passed }}"


def test_the_tested_code_gets_no_right_to_write():
    """test.yml's jobs may have at most what the call gives, and `next` asks for one of them."""
    assert RELEASE["permissions"] == {} and TESTS["permissions"] == {"contents": "read"}
    assert {job for job, spec in TESTS["jobs"].items() if "permissions" in spec} == {"next"}
    assert "!inputs.commit" in TESTS["jobs"]["next"]["if"]
    given = RELEASE["jobs"]["tests"]["permissions"]
    assert given == {"contents": "read", **TESTS["jobs"]["next"]["permissions"]}


def test_every_checkout_of_the_tests_takes_the_asked_commit():
    taken = [step["with"].get("ref") for job in TESTS["jobs"].values() for step in job.get("steps", [])
             if step.get("uses", "").startswith("actions/checkout")]
    assert taken and set(taken) == {"${{ inputs.commit }}"}


def test_a_release_run_has_every_part_and_only_all_of_them_green_pass(tmp_path):
    jobs = TESTS["jobs"]
    last = jobs["complete"]
    assert last["if"] == "${{ !cancelled() && inputs.commit }}"
    assert TESTS[True]["workflow_call"]["outputs"]["passed"]["value"] == "${{ jobs.complete.outputs.passed }}"
    reached, reach = set(), list(last["needs"])
    while reach:
        job = reach.pop()
        reached.add(job)
        reach += jobs[job].get("needs", [])
    assert reached == set(jobs) - {"complete", "next"}
    (step,) = last["steps"]
    assert step["env"]["RESULTS"] == "${{ join(needs.*.result, ' ') }}"
    green = ["success"] * len(last["needs"])
    for results in (green, green[1:], ["skipped", *green[1:]], [*green[1:], "cancelled"], ["failure", *green[1:]], []):
        output = tmp_path / "output"; output.write_text("")
        done = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, env={
            "PATH": "/usr/bin:/bin", "RESULTS": " ".join(results), "GITHUB_OUTPUT": str(output)})
        assert (done.returncode == 0) is (output.read_text() == "passed=true\n") is (results == green), results


# --- the suite in one process -------------------------------------------------------------------

def test_a_one_process_run_that_was_cut_off_is_not_called_a_failure(tmp_path):
    doc = yaml.safe_load((REPO / ".github/workflows/one-process.yml").read_text())
    assert doc[True] == {"schedule": [{"cron": "23 7 * * *"}]} and set(doc["jobs"]) == {"pytest", "report"}
    report = doc["jobs"]["report"]
    # always(): a job that hits its time limit ends cancelled, not failed.
    assert report["if"] == "always() && needs.pytest.result != 'success'" and report["permissions"] == {"issues": "write"}
    (step,) = report["steps"]
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/bash\n[ "$2" = list ] || printf "%s\\n" "$@" >> "{tmp_path}/sent"\n'); gh.chmod(0o755)
    said = {}
    for result in ("cancelled", "failure"):
        (tmp_path / "sent").write_text("")
        subprocess.run(["bash", "-e", "-c", step["run"]], check=True, env={
            "PATH": f"{tmp_path}:/usr/bin:/bin", "RESULT": result, "GITHUB_SHA": SHA, "RUN_URL": "run/9"})
        said[result] = (tmp_path / "sent").read_text()
        assert "run/9" in said[result] and "nightly-one-process" in said[result]
    assert "did not finish" in said["cancelled"] and "not a failed test" in said["cancelled"]
    assert not re.search(r"in one process failed", said["cancelled"]) and "in one process failed" in said["failure"]
