"""Main's Linux test runs: start the next one when it is due, and say what each commit has.
Also start the nightly, which adds macOS (tests/release_runs.py).

`.github/workflows/main-tests.yml` runs this at every merge, at the end of every Linux
run and every three hours. Each time it reads the state from GitHub anew, so the next
look makes good one that failed. That can be hours later, so a look tries again
when GitHub answers with an error. Looks run one at a time.

A run starts at the earliest APART after the one before it. A look that finds a commit without a
run before then waits, and starts one for what is main's newest commit by that time: no other look might
follow a burst's last merge. Meanwhile it reads the state anew every PART, because the looks behind it
wait too. A run started by hand waits for nothing, and the hour counts from it, as from a re-run.

A Linux run is a run of test.yml that was started by hand or by this file on main. A
finished one counts whatever its result, also `cancelled`, which is what GitHub calls a
run that a time limit cut off. Otherwise a commit that hangs would be started for ever.

The commit status "linux tests on main":

- green: a green Linux run contains the commit, its own or a later one;
- red: the commit's own run did not pass. A later green run does not change that;
- yellow: no green Linux run contains it yet.

The nightly starts at the first look after NIGHT_STARTS, once a night. GitHub starts a
workflow's own schedule hours late: 6 to 11 hours in December 2026.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import time

CONTEXT = "linux tests on main"
WORKFLOW = "test.yml"
RELEASE_WORKFLOW = "release-tests.yml"
NIGHT_STARTS = 3  # UTC: 10 pm in New York, 11 pm in summer
# How far back a status is written, and the history main-tests.yml checks out. A commit
# further back than this without a green run stays yellow. Main had 126 merges on its busiest day so far.
COMMITS = 200
ATTEMPTS = 4
APART = timedelta(hours=1)  # a run costs more than two machine hours, whatever it tests
PART = timedelta(minutes=5)


def _finished(run):
    return run["status"] == "completed"


def due(commits, runs):
    """Whether to start a run: none is going or waiting, and the newest commit has had none.

    `push` runs are those from before main's runs were started here. One still going
    shares the Linux runs' concurrency group. Its result is no Linux run's. GitHub can re-run
    them for 30 days: from 23 January 2027 on, nothing here needs to know them."""
    return (all(map(_finished, runs))
            and commits[0] not in {run["head_sha"] for run in runs if run["event"] != "push"})


def next_start(runs):
    """When the next run may start."""
    return max((datetime.fromisoformat(run["run_started_at"].replace("Z", "+00:00")) + APART for run in runs),
               default=datetime.min.replace(tzinfo=timezone.utc))


def wanted(commits, before, runs):
    """The status (state, text, link) each commit should have. `commits` are main's, newest
    first; `before` holds the statuses they have now. Commits older than the first one ever
    given a status get none."""
    runs = [run for run in runs if run["event"] != "push"]
    own = {run["head_sha"]: run for run in sorted(runs, key=lambda run: run["id"])}
    known = {run["html_url"] for run in runs}
    oldest = max((i for i, sha in enumerate(commits) if sha in before or sha in own), default=0)
    result, cover = {}, None
    for sha in commits[:oldest + 1]:
        run, old = own.get(sha), before.get(sha)
        if run and not _finished(run):
            new = "pending", "The Linux run of this commit has not ended yet.", run["html_url"]
        elif run and run["conclusion"] == "success":
            cover = run
            new = "success", "The Linux run of this commit passed.", run["html_url"]
        elif run:
            how = "was cut off by a time limit or stopped" if run["conclusion"] == "cancelled" else "failed"
            new = "failure", f"The Linux run of this commit {how}.", run["html_url"]
        elif cover:
            new = "success", f"Covered by the Linux run of {cover['head_sha'][:12]}.", cover["html_url"]
        elif old and old[0] != "pending" and old[2] not in known:
            new = old  # its run is older than the ones GitHub listed
        else:
            new = "pending", "No green Linux run contains this commit yet.", ""
        result[sha] = new
    return result


def _runs(hub):
    """Every Linux run as it is now. GitHub's list can still show a run as going when the run
    itself has ended. A look that believed the list would start nothing, and no look might follow."""
    return [run if _finished(run) else hub.run(run["id"]) for run in hub.runs()]


def _start(hub, runs):
    """Start a run and wait until GitHub lists it, or the next look would start another. An
    error can also come from a start that worked, so the list is read before a second try."""
    seen = {run["id"] for run in runs}
    for attempt in range(ATTEMPTS):
        try:
            hub.start()
            sent = True
        except subprocess.CalledProcessError:
            sent = False
            if attempt == ATTEMPTS - 1:
                raise
        waits = 0
        while sent or waits < 6:
            hub.wait()
            waits += 1
            runs = _runs(hub)
            if {run["id"] for run in runs} - seen:
                return runs


def nightly_due(now, runs):
    """Whether no nightly has started since this night began. A night lasts until the next one,
    so one that nothing looked for in the dark still comes in the morning."""
    night = now.replace(hour=NIGHT_STARTS, minute=0, second=0, microsecond=0)
    if night > now:
        night -= timedelta(days=1)
    began = night.strftime("%Y-%m-%dT%H:%M:%SZ")
    return not any(run["display_title"].startswith("nightly ") and run["created_at"] >= began for run in runs)


def _nightly(hub, commit):
    """Start the nightly if it is due, and wait until GitHub lists it, or the next look would
    start another. After an error the next look tries again, when the list says what became of it."""
    if not nightly_due(hub.now(), hub.release_runs()):
        return
    hub.start_nightly(commit)
    for _ in range(12):
        hub.wait()
        if not nightly_due(hub.now(), hub.release_runs()):
            return


def _after_a_wait(hub, moment):
    """Main and its runs at this moment, or a PART from now if that is earlier. While GitHub does not
    answer it goes on waiting: no other look might follow."""
    while True:
        hub.wait_until(min(moment, hub.now() + PART))
        with contextlib.suppress(subprocess.CalledProcessError):
            return hub.commits(), _runs(hub)
        moment = hub.now() + PART


def look(hub, after=None):
    """Wait for the run that is ending, start a run and the nightly if they are due, then write
    the statuses: a status that cannot be written must not keep a run from starting, nor a
    nightly that cannot be started a status from being written."""
    if after:
        ending = now = hub.run(after)
        # A higher attempt is a re-run. Its own last job asks for a look.
        while not _finished(now) and now["run_attempt"] == ending["run_attempt"]:
            hub.wait()
            now = hub.run(after)
    commits, runs = hub.commits(), _runs(hub)
    while due(commits, runs) and hub.now() < next_start(runs):
        # A run's result and the nightly don't wait for the hour. What fails here is tried again.
        for part in (lambda: _nightly(hub, commits[0]), lambda: _write(hub, commits, runs)):
            with contextlib.suppress(subprocess.CalledProcessError):
                part()
        commits, runs = _after_a_wait(hub, next_start(runs))
    if due(commits, runs):
        runs = _start(hub, runs)
    try:
        _nightly(hub, commits[0])
    finally:
        _write(hub, commits, runs)


def _write(hub, commits, runs):
    before = hub.statuses(commits)
    for sha, status in wanted(commits, before, runs).items():
        if status != before.get(sha):
            hub.set_status(sha, *status)


class GitHub:
    def __init__(self, repo):
        self.repo = repo

    def _run(self, command, attempts=ATTEMPTS, **options):
        for attempt in range(1, attempts + 1):
            try:
                return subprocess.run(command, stdout=subprocess.PIPE, text=True, check=True, **options).stdout
            except subprocess.CalledProcessError:
                if attempt == attempts:
                    raise
                time.sleep(10 * attempt)

    def _api(self, path, attempts=ATTEMPTS, **body):
        command = ["gh", "api", path]
        if body:
            command += ["--method", "POST", "--input", "-"]
        return json.loads(self._run(command, attempts, input=json.dumps(body) if body else None) or "null")

    def wait(self):
        time.sleep(5)

    def wait_until(self, moment):
        print(f"Waiting until {moment:%H:%M} UTC: a Linux run starts at the earliest an hour after the one before it.", flush=True)
        time.sleep(max(0, (moment - self.now()).total_seconds()))

    def run(self, run_id):
        return self._api(f"repos/{self.repo}/actions/runs/{run_id}")

    def runs(self):
        path = f"repos/{self.repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=100&event="
        return [run for event in ("workflow_dispatch", "push")
                for run in self._api(path + event)["workflow_runs"]]

    def start(self):
        print("Starting a Linux run of main.")
        self._api(f"repos/{self.repo}/actions/workflows/{WORKFLOW}/dispatches", attempts=1, ref="main")

    def now(self):
        return datetime.now(timezone.utc)

    def release_runs(self):
        return self._api(f"repos/{self.repo}/actions/workflows/{RELEASE_WORKFLOW}/runs?per_page=100")["workflow_runs"]

    def start_nightly(self, commit):
        print(f"Starting the nightly on {commit}.")
        self._api(f"repos/{self.repo}/actions/workflows/{RELEASE_WORKFLOW}/dispatches", attempts=1, ref="main",
                  inputs={"commit": commit, "nightly": "true"})

    def commits(self):
        """Main's own commits, newest first: each merge, without the commits it brought in.
        No --depth here: it would cut the history of whoever's clone this runs in. The
        workflow's checkout sets how much history there is."""
        self._run(["git", "fetch", "-q", "origin", "main"])
        return self._run(["git", "rev-list", "--first-parent", f"--max-count={COMMITS}", "FETCH_HEAD"]).split()

    def statuses(self, commits):
        owner, name = self.repo.split("/")
        found = {}
        for at in range(0, len(commits), 100):
            part = commits[at:at + 100]
            fields = " ".join(
                f'c{i}: object(oid: "{sha}") {{ ... on Commit {{ status {{ context(name: "{CONTEXT}") '
                "{ state description targetUrl } } } }" for i, sha in enumerate(part))
            answer = self._api("graphql", query=f'{{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            for i, sha in enumerate(part):
                status = ((answer["data"]["repository"][f"c{i}"] or {}).get("status") or {}).get("context")
                if status:
                    found[sha] = (status["state"].lower(), status["description"] or "", status["targetUrl"] or "")
        return found

    def set_status(self, sha, state, text, link, context=CONTEXT):
        print(f"{sha[:12]} {state}: {text}")
        self._api(f"repos/{self.repo}/statuses/{sha}", state=state, description=text, context=context,
                  **({"target_url": link} if link else {}))
        time.sleep(1)  # GitHub allows 80 such requests a minute


if __name__ == "__main__":
    look(GitHub(os.environ["GITHUB_REPOSITORY"]), int(sys.argv[1]) if sys.argv[1:] and sys.argv[1] else None)
