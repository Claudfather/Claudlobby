"""Main's full test runs: start the next one when it is due, and say what each commit has.

`.github/workflows/main-tests.yml` runs this at every merge, at the end of every full
run and every three hours. Each time it reads the state from GitHub anew, so the next
look makes good one that failed. That can be three hours later, so a look tries again
when GitHub answers with an error. Looks run one at a time.

A full run is a run of test.yml that was started by hand or by this file on main. A
finished one counts whatever its result, also `cancelled`, which is what GitHub calls a
run that a time limit cut off. Otherwise a commit that hangs would be started for ever.

The commit status "full tests on main":

- green: a green full run contains the commit, its own or a later one;
- red: the commit's own run did not pass. A later green run does not change that;
- yellow: no green full run contains it yet.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

CONTEXT = "full tests on main"
WORKFLOW = "test.yml"
# How far back a status is written, and the history main-tests.yml checks out. A commit
# further back than this without a green run stays yellow. Main had 126 merges on its busiest day so far.
COMMITS = 200
ATTEMPTS = 4


def _finished(run):
    return run["status"] == "completed"


def due(commits, runs):
    """Whether to start a run: none is going or waiting, and the newest commit has had none.

    `push` runs are those from before main's runs were started here. One still going
    shares the full runs' concurrency group. Its result is no full run's. GitHub can re-run
    them for 30 days: from 23 January 2027 on, nothing here needs to know them."""
    return (all(map(_finished, runs))
            and commits[0] not in {run["head_sha"] for run in runs if run["event"] != "push"})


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
            new = "pending", "The full run of this commit has not ended yet.", run["html_url"]
        elif run and run["conclusion"] == "success":
            cover = run
            new = "success", "The full run of this commit passed.", run["html_url"]
        elif run:
            how = "was cut off by a time limit or stopped" if run["conclusion"] == "cancelled" else "failed"
            new = "failure", f"The full run of this commit {how}.", run["html_url"]
        elif cover:
            new = "success", f"Covered by the full run of {cover['head_sha'][:12]}.", cover["html_url"]
        elif old and old[0] != "pending" and old[2] not in known:
            new = old  # its run is older than the ones GitHub listed
        else:
            new = "pending", "No green full run contains this commit yet.", ""
        result[sha] = new
    return result


def _runs(hub):
    """Every full run as it is now. GitHub's list can still show a run as going when the run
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


def look(hub, after=None):
    """Wait for the run that is ending, start a run if one is due, then write the statuses:
    a status that cannot be written must not keep a run from starting."""
    if after:
        ending = now = hub.run(after)
        # A higher attempt is a re-run. Its own last job asks for a look.
        while not _finished(now) and now["run_attempt"] == ending["run_attempt"]:
            hub.wait()
            now = hub.run(after)
    commits, runs = hub.commits(), _runs(hub)
    if due(commits, runs):
        runs = _start(hub, runs)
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

    def run(self, run_id):
        return self._api(f"repos/{self.repo}/actions/runs/{run_id}")

    def runs(self):
        path = f"repos/{self.repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=100&event="
        return [run for event in ("workflow_dispatch", "push")
                for run in self._api(path + event)["workflow_runs"]]

    def start(self):
        print("Starting a full run of main.")
        self._api(f"repos/{self.repo}/actions/workflows/{WORKFLOW}/dispatches", attempts=1, ref="main")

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

    def set_status(self, sha, state, text, link):
        print(f"{sha[:12]} {state}: {text}")
        self._api(f"repos/{self.repo}/statuses/{sha}", state=state, description=text, context=CONTEXT,
                  **({"target_url": link} if link else {}))
        time.sleep(1)  # GitHub allows 80 such requests a minute


if __name__ == "__main__":
    look(GitHub(os.environ["GITHUB_REPOSITORY"]), int(sys.argv[1]) if sys.argv[1:] and sys.argv[1] else None)
