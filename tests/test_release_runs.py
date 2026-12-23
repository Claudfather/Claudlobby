"""A release run tests one exact commit of main, and `release tests` says what came of it."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from tests import main_runs, release_runs
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parents[1]
RELEASE = yaml.safe_load((REPO / ".github/workflows/release-tests.yml").read_text())
TESTS = yaml.safe_load((REPO / ".github/workflows/test.yml").read_text())
SHA, OTHER, OLD = "a" * 40, "b" * 40, "c" * 40
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
OWN = 50
LINK = "https://github.example/o/n/actions/runs/50"


def _status(state, created="2026-12-24T01:00:00Z"):
    return {"state": state, "created_at": created, "target_url": "run/40"}


class Hub:
    def __init__(self, status=None, runs=(), main=(SHA,), ended=()):
        self.status, self.runs, self.main, self.ended = status, list(runs), main, ended
        self.written, self.issues = [], []

    def history(self):
        return [*self.main, release_runs.FIRST, OLD]

    def run(self, number):
        return {"status": "completed" if number in self.ended else "in_progress"}

    def release_runs(self):
        return [self._run(OWN, SHA), *self.runs]

    @staticmethod
    def _run(number, commit, status="in_progress", kind="release"):
        return {"id": number, "display_title": f"{kind} tests of {commit}", "status": status, "html_url": f"run/{number}"}

    def release_status(self, _commit):
        return self.status

    def named(self):
        return "", ""

    def set_status(self, *status):
        self.written.append(status)

    def report(self, body):
        self.issues.append(body)


def _check(hub, commit=SHA, nightly=False, attempt=1):
    return release_runs.check(hub, commit, nightly, OWN, attempt, "run/50", NOW)


# --- before the tests ----------------------------------------------------------------------------

@pytest.mark.parametrize("commit,hub,said", [
    ("a" * 12, Hub(main=("a" * 12,)), "full 40-character"),
    ("main", Hub(main=("main",)), "full 40-character"),
    ("A" * 40, Hub(main=("A" * 40,)), "full 40-character"),
    (f"{SHA}\n", Hub(main=(f"{SHA}\n",)), "full 40-character"),
    (OTHER, Hub(), "not one of main's own commits"),
    (OLD, Hub(), "before main's tests ran in today's parts"),
], ids=["short", "a-branch", "capitals", "a-line-end", "not-on-main", "too-old"])
def test_a_commit_that_cannot_be_tested_is_refused_and_gets_no_status(commit, hub, said):
    with pytest.raises(release_runs.Refused, match=said):
        _check(hub, commit)
    assert hub.written == []


def test_the_first_commit_with_todays_parts_is_taken():
    assert _check(Hub(), release_runs.FIRST) is True


@pytest.mark.parametrize("before", [None, _status("pending")], ids=["none", "of-a-run-that-died"])
def test_the_first_run_of_a_commit_is_pending_with_its_link(before):
    hub = Hub(before)
    assert _check(hub) is True
    (status,) = hub.written
    assert (status[0], status[1], status[3], status[4]) == (SHA, "pending", "run/50", "release tests")


@pytest.mark.parametrize("state,nightly,created,runs", [
    ("success", False, "2026-12-01T00:00:00Z", False),
    ("success", True, "2026-12-24T00:00:01Z", False),  # under twelve hours ago
    ("success", True, "2026-12-24T00:00:00Z", True),
    ("failure", False, "2026-12-24T11:00:00Z", True),
    ("failure", True, "2026-12-24T11:00:00Z", True),
])
def test_a_commit_with_a_result_keeps_it_while_it_is_tested_again(state, nightly, created, runs):
    hub = Hub(_status(state, created))
    assert _check(hub, nightly=nightly) is runs
    assert hub.written == []


@pytest.mark.parametrize("other,nightly,attempt,runs", [
    (Hub._run(OWN - 1, SHA), False, 1, False),
    (Hub._run(OWN - 1, SHA, "queued", kind="nightly"), False, 1, False),
    (Hub._run(OWN + 1, SHA), False, 1, True),  # that one looks later and gives way
    (Hub._run(OWN + 1, SHA), False, 2, False),  # a re-run keeps its number
    (Hub._run(OWN - 1, SHA, "completed"), False, 1, True),
    (Hub._run(OWN - 2, SHA), False, 1, True),  # the list lags: the run itself has ended
    (Hub._run(OWN - 1, OTHER), False, 1, True),
    (Hub._run(OWN - 1, SHA), True, 1, True),  # its failure would open no issue
    (Hub._run(OWN - 1, SHA, kind="nightly"), True, 1, False),
], ids=["going", "waiting", "a-later-one", "a-later-one-at-a-re-run", "ended", "ended-by-now", "another-commit",
        "a-nightly-beside-a-release-run", "a-nightly-beside-a-nightly"])
def test_a_commit_whose_run_is_going_gets_no_second_one(other, nightly, attempt, runs):
    hub = Hub(runs=[other], ended=(OWN - 2,))
    assert _check(hub, nightly=nightly, attempt=attempt) is runs
    assert bool(hub.written) is runs


# --- after the tests -----------------------------------------------------------------------------

def _result(monkeypatch, hub, passed, how, nightly, checked="true"):
    monkeypatch.setattr(release_runs, "Hub", lambda _repo: hub)
    for name, value in {"GITHUB_REPOSITORY": "o/n", "GITHUB_SERVER_URL": "https://github.example", "COMMIT": SHA,
                        "GITHUB_RUN_ID": str(OWN), "NIGHTLY": json.dumps(nightly), "CHECKED": checked,
                        "PASSED": passed, "RESULT": how}.items():
        monkeypatch.setenv(name, value)
    assert release_runs.main(["result"]) == 0


@pytest.mark.parametrize("passed,how,nightly,state,issue", [
    ("true", "success", False, "success", False),
    ("true", "success", True, "success", False),
    ("true", "cancelled", False, "failure", False),  # the output of an earlier attempt
    ("", "failure", False, "failure", False),  # started by hand: seen on the commit only
    ("", "failure", True, "failure", True),
    ("", "cancelled", True, "failure", True),
    ("", "success", True, "failure", True),  # a part was skipped, and nothing failed
    ("", "skipped", False, "failure", False),
])
def test_only_a_complete_green_run_is_green_and_only_a_red_nightly_writes_an_issue(
        monkeypatch, passed, how, nightly, state, issue):
    hub = Hub(_status("success"))
    _result(monkeypatch, hub, passed, how, nightly)
    ((sha, written, text, link, context),) = hub.written
    assert (sha, written, link, context) == (SHA, state, LINK, "release tests")
    assert len(text) <= 140  # GitHub takes no more
    assert len(hub.issues) == issue and all(SHA in body and LINK in body for body in hub.issues)


@pytest.mark.parametrize("state,number,green", [
    ("failure", OWN + 10, False), ("failure", OWN, True), ("failure", OWN - 10, True), ("success", OWN + 10, True)])
def test_a_re_run_of_an_older_run_does_not_hide_a_later_red(monkeypatch, state, number, green):
    hub = Hub({**_status(state), "target_url": f"run/{number}"})
    _result(monkeypatch, hub, "true", "success", False)
    assert [status[1] for status in hub.written] == ["success"] * green


def test_a_nightly_whose_check_failed_writes_its_issue_and_no_status(monkeypatch):
    hub = Hub()
    _result(monkeypatch, hub, "", "skipped", True, checked="")
    assert hub.written == [] and len(hub.issues) == 1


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


def _git_env():
    return constructed_env(GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="CI", GIT_AUTHOR_EMAIL="ci@example.invalid",
                           GIT_COMMITTER_NAME="CI", GIT_COMMITTER_EMAIL="ci@example.invalid")


def test_only_mains_own_commits_are_its_history(tmp_path, monkeypatch):
    env = _git_env()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], env=env, text=True).strip()

    git("init", "-q", "-b", "main"); git("commit", "-qm", "old", "--allow-empty"); old = git("rev-parse", "HEAD")
    git("checkout", "-qb", "topic"); git("commit", "-qm", "topic", "--allow-empty")
    git("checkout", "-q", "main"); git("merge", "-q", "--no-ff", "-m", "merge", "topic"); merge = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", "main")
    monkeypatch.chdir(tmp_path)
    assert release_runs.Hub("owner/name").history() == [merge, old]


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


# --- the newest version that passed ----------------------------------------------------------------

@pytest.mark.parametrize("statuses,newest", [
    ({SHA: "success", OTHER: "success"}, SHA),
    ({SHA: "failure", OTHER: "success"}, OTHER),
    ({SHA: "pending", OTHER: "success"}, OTHER),
    ({OTHER: "success"}, OTHER),
    ({SHA: "failure", OTHER: "failure"}, ""),
    ({"d" * 40: "success"}, ""),  # a run's name can hold a commit that is not main's
], ids=["the-newest", "red", "not-ended", "never-tested", "none-is-green", "not-mains"])
def test_the_newest_green_commit_of_main_is_named(statuses, newest):
    hub = Hub(main=(SHA, OTHER))
    hub.release_runs = lambda: [Hub._run(number, commit) for number, commit in enumerate(statuses)]
    hub.release_status = lambda commit: _status(statuses[commit])
    assert release_runs.newest_green(hub) == newest


def test_a_named_commit_whose_run_is_no_longer_listed_stays_named():
    hub = Hub(_status("success"), main=(SHA, OTHER))
    hub.release_runs = lambda: []
    hub.named = lambda: ("d" * 40, f"{OTHER}\n")
    assert release_runs.newest_green(hub) == OTHER


def test_the_version_is_one_file_on_a_branch_of_its_own_and_nothing_else_is_pushed(tmp_path, monkeypatch):
    env = _git_env()
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"

    def git(*args):
        return subprocess.check_output(["git", *map(str, args)], env=env, text=True)

    def refs():
        return dict(reversed(line.split()) for line in git("ls-remote", origin).splitlines() if "refs/" in line)

    git("init", "-q", "--bare", "-b", "main", origin)
    git("clone", "-q", origin, clone)
    git("-C", clone, "commit", "-qm", "main", "--allow-empty")
    git("-C", clone, "push", "-q", "origin", "HEAD:refs/heads/main")
    before = refs()
    monkeypatch.chdir(clone)
    real, pushes = subprocess.run, []

    def run(command, **options):
        pushes.extend([command] if "push" in command else [])
        return real(command, **{"env": env, **options})

    monkeypatch.setattr(main_runs.subprocess, "run", run)
    hub = release_runs.Hub("owner/name")
    for commit, history in ((SHA, 1), (SHA, 1), (OTHER, 2), ("", 3), ("", 3), (SHA, 4)):
        hub.name_tested(commit)
        git("-C", clone, "fetch", "-q", "origin")
        now = refs()
        assert git("-C", origin, "show", "tested:version") == (f"{commit}\n" if commit else "")
        assert git("-C", origin, "ls-tree", "-r", "--name-only", "tested") == "version\n"
        assert git("-C", origin, "rev-list", "--count", "tested") == f"{history}\n"
        assert now.pop("refs/heads/tested") and now == before
    assert len(pushes) == 4
    for push in pushes:
        assert push[:3] == ["git", "push", "origin"] and re.fullmatch("[0-9a-f]{40}:refs/heads/tested", push[3])
        assert len(push) == 4
    for wrong in ("main", SHA[:12], f"{SHA}\n", f"{SHA} {OTHER}"):
        with pytest.raises(ValueError):
            hub.name_tested(wrong)


# --- the workflow --------------------------------------------------------------------------------

def test_a_release_run_is_started_by_hand_or_by_mains_looks_and_tests_the_commit():
    assert set(RELEASE[True]) == {"workflow_dispatch"}  # YAML reads `on` as true
    inputs = RELEASE[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"commit", "nightly"} and inputs["commit"]["required"] is True
    # decide() finds a commit's runs by this name, and main_runs.nightly_due the nightlies.
    assert RELEASE["run-name"] == "${{ inputs.nightly && 'nightly' || 'release' }} tests of ${{ inputs.commit }}"
    jobs = RELEASE["jobs"]
    assert set(jobs) == {"check", "tests", "result", "tested"}
    assert jobs["check"]["if"] == "github.ref == 'refs/heads/main'"
    assert jobs["check"]["concurrency"] == {"group": "release-tests-check", "queue": "max"}
    assert jobs["tests"]["uses"] == "./.github/workflows/test.yml"
    assert jobs["tests"]["with"] == {"commit": "${{ inputs.commit }}"}
    assert jobs["tests"]["if"] == "needs.check.outputs.run == 'true'"
    assert jobs["result"]["if"] == (
        "always() && (needs.check.outputs.run == 'true' "
        """|| inputs.nightly && contains(fromJSON('["failure", "cancelled"]'), needs.check.result))""")
    assert jobs["result"]["needs"] == ["check", "tests"]
    for job, command in (("check", "check"), ("result", "result")):
        assert jobs[job]["steps"][0]["with"]["ref"] == "main"  # the rules are main's, whatever is tested
        assert jobs[job]["steps"][-1]["run"] == f"python3 tests/release_runs.py {command}"
    given = jobs["result"]["steps"][-1]["env"]
    assert [given[name] for name in ("CHECKED", "PASSED", "RESULT")] == [
        "${{ needs.check.outputs.run }}", "${{ needs.tests.outputs.passed }}", "${{ needs.tests.result }}"]


def test_the_tested_code_gets_no_right_to_write():
    """test.yml's jobs may have at most what the call gives, and `next` asks for one of them."""
    assert RELEASE["permissions"] == {} and TESTS["permissions"] == {"contents": "read"}
    assert {job for job, spec in TESTS["jobs"].items() if "permissions" in spec} == {"next"}
    assert "!inputs.commit" in TESTS["jobs"]["next"]["if"]
    given = RELEASE["jobs"]["tests"]["permissions"]
    assert given == {"contents": "read", **TESTS["jobs"]["next"]["permissions"]}


def test_one_job_alone_may_write_to_the_repository_and_runs_mains_code_only():
    """It gets nothing from the tests: no output, artifact or commit, and no action but the checkout. A workflow
    that states no rights has the repository's default, which is to read."""
    holders = set()
    for path in (REPO / ".github/workflows").glob("*.y*ml"):
        doc = yaml.safe_load(path.read_text())
        for name, given in [(None, doc.get("permissions")), *((n, j.get("permissions")) for n, j in doc["jobs"].items())]:
            if given == "write-all" or isinstance(given, dict) and given.get("contents") == "write":
                holders.add((path.name, name))
    assert holders == {("release-tests.yml", "tested")}
    job = RELEASE["jobs"]["tested"]
    assert job == {
        "name": "Name the newest version that passed",
        "needs": ["result"],
        "if": "always() && needs.result.result == 'success'",
        "concurrency": {"group": "release-tests-tested", "queue": "max"},
        "runs-on": "ubuntu-latest",
        "timeout-minutes": 10,
        "permissions": {"actions": "read", "contents": "write", "statuses": "read"},
        "steps": [
            {"uses": "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
             "with": {"ref": "main", "fetch-depth": 0, "filter": "blob:none"}},
            {"env": {"GH_TOKEN": "${{ github.token }}"}, "run": "python3 tests/release_runs.py tested"},
        ]}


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
