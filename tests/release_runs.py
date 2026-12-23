"""Release runs: every test on one exact commit of main, and the nightly, which is one too.

`.github/workflows/release-tests.yml` runs `check` before the tests and `result` after them.

The commit status "release tests":

- green: every part of a complete run passed, macOS included;
- red: the last complete run did not pass, or was cut off or stopped;
- yellow: the commit's first run has not ended yet.

It changes only when a run has ended, so a commit that passed stays green while it is
tested again. A commit without this status was never tested.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.main_runs import GitHub  # noqa: E402

CONTEXT = "release tests"
WRITER = "github-actions[bot]"  # the workflow's own token
FRESH = timedelta(hours=12)
NIGHTLY_LABEL = "nightly-macos"


class Refused(Exception):
    """This commit cannot be tested."""


def decide(hub, commit, nightly, own_id, now):
    """(whether to run the tests, why)."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Refused("Give the full 40-character id of the commit, in small letters.")
    if not hub.on_main(commit):
        raise Refused(f"{commit} is not one of main's own commits.")
    if not hub.has_these_parts(commit):
        raise Refused(f"{commit} is from before main's tests ran in today's parts (#3780, 2026-12-23), so this run "
                      "cannot test it.")
    # A later run of the same commit looks after this one and sees it going.
    going = [run for run in hub.release_runs() if run["display_title"].endswith(f" {commit}")
             and run["status"] != "completed" and run["id"] < own_id]
    if going:
        return False, f"A run of this commit is going: {going[0]['html_url']}"
    status = hub.release_status(commit)
    if status and status["state"] == "success":
        passed = datetime.fromisoformat(status["created_at"].replace("Z", "+00:00"))
        if not nightly or now - passed < FRESH:
            return False, f"This commit already passed: {status['target_url']}"
    return True, f"Testing {commit}."


def check(hub, commit, nightly, own_id, link, now):
    run, why = decide(hub, commit, nightly, own_id, now)
    print(why)
    if run and hub.release_status(commit) is None:
        hub.set_status(commit, "pending", "Its first release run has not ended yet.", link, CONTEXT)
    return run


def result(hub, commit, nightly, passed, how, link):
    if passed:
        hub.set_status(commit, "success", "Every test passed on Linux and macOS.", link, CONTEXT)
        return
    text = "The release run was cut off or stopped." if how == "cancelled" else "The release run did not pass."
    hub.set_status(commit, "failure", text, link, CONTEXT)
    if nightly:
        hub.report(f"The nightly run of main at {commit} did not pass: {link}\n\nFix main, or quarantine a flaky test "
                   "under its own issue (documentation/test-suite.md). A job marked `cancelled` ran into its time limit "
                   "or was stopped, which is no failed test.")


class Hub(GitHub):
    def on_main(self, commit):
        """Main's own commits only: a commit that a merge brought in was never main."""
        return commit in self._run(["git", "rev-list", "--first-parent", "origin/main"]).split()

    def has_these_parts(self, commit):
        """Whether its tests/ci_shards.py knows every part that test.yml has today."""
        shown = subprocess.run(["git", "show", f"{commit}:tests/ci_shards.py"], stdout=subprocess.PIPE, text=True)
        return '\n    "pytest":' in shown.stdout

    def release_status(self, commit):
        """The newest one, or None."""
        written = self._api(f"repos/{self.repo}/commits/{commit}/statuses?per_page=100")
        return next((status for status in written if status["context"] == CONTEXT
                     and (status["creator"] or {}).get("login") == WRITER), None)

    def report(self, body):
        self._run(["gh", "label", "create", NIGHTLY_LABEL, "--force", "--color", "B60205",
                   "--description", "The nightly run of main failed"])
        found = json.loads(self._run(["gh", "issue", "list", "--label", NIGHTLY_LABEL, "--state", "open", "--json", "number"]))
        if found:
            self._run(["gh", "issue", "comment", str(found[0]["number"]), "--body", body], attempts=1)
        else:
            self._run(["gh", "issue", "create", "--title", "Nightly run of main failed", "--label", NIGHTLY_LABEL,
                       "--body", body], attempts=1)


def main(argv):
    env = os.environ
    hub, commit, nightly = Hub(env["GITHUB_REPOSITORY"]), env["COMMIT"], env["NIGHTLY"] == "true"
    link = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    if argv == ["result"]:
        result(hub, commit, nightly, env["PASSED"] == "true", env["RESULT"], link)
        return 0
    try:
        run = check(hub, commit, nightly, int(env["GITHUB_RUN_ID"]), link, datetime.now(timezone.utc))
    except Refused as error:
        print(f"::error::{error}")
        return 1
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"run={json.dumps(run)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
