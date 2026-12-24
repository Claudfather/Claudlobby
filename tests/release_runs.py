"""Release runs: every test on one exact commit of main, and the nightly, which is one too.

`.github/workflows/release-tests.yml` runs `check` before the tests, and `result` and `tested` after them.

The commit status "release tests":

- green: every part of a complete run passed, macOS included;
- red: the last run did not pass, or was cut off or stopped. Only that run or a later one
  makes it green again: a re-run of an older one repeats only some of its parts;
- yellow: the commit's first run has not ended yet.

It changes only when a run has ended, so a commit that passed stays green while it is
tested again. A commit without this status was never tested.

The branch `tested` holds one file, `version`: the id of main's newest commit that is green, or
nothing when none is. A computer reads it with git to find the newest version it may move to.
The branch has a history of its own, one commit for each change, and no other file.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.main_runs import GitHub  # noqa: E402

CONTEXT = "release tests"
WRITER = "github-actions[bot]"  # the workflow's own token
FRESH = timedelta(hours=12)
FIRST = "de2903e1d15d5f24c893805e2d9123abd0c8815a"  # main has today's parts since this merge (#3780)
BRANCH, FILE = "tested", "version"
NIGHTLY_LABEL = "nightly-macos"


class Refused(Exception):
    """This commit cannot be tested."""


def _going(hub, commit, nightly, own_id, attempt):
    """The runs of this commit that this one gives way to. A nightly gives way to a nightly
    only: another run's failure would not be written on the nightly's issue."""
    for run in hub.release_runs():
        kind, _, tested = run["display_title"].partition(" tests of ")
        if tested != commit or run["id"] == own_id or run["status"] == "completed" or nightly and kind != "nightly":
            continue
        # A later run looks after this one and gives way itself, unless this is a re-run,
        # which keeps its old number. The list can show a run as going when it has ended.
        if (run["id"] < own_id or attempt > 1) and hub.run(run["id"])["status"] != "completed":
            yield run


def decide(hub, commit, nightly, own_id, attempt, now):
    """(whether to run the tests, why)."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Refused("Give the full 40-character id of the commit, in small letters.")
    history = hub.history()
    if commit not in history:
        raise Refused(f"{commit} is not one of main's own commits.")
    if history.index(commit) > history.index(FIRST):
        raise Refused(f"{commit} is from before main's tests ran in today's parts (#3780, 2026-12-23), so this run "
                      "cannot test it.")
    for run in _going(hub, commit, nightly, own_id, attempt):
        return False, f"A run of this commit is going: {run['html_url']}"
    status = hub.release_status(commit)
    if status and status["state"] == "success":
        passed = datetime.fromisoformat(status["created_at"].replace("Z", "+00:00"))
        if not nightly or now - passed < FRESH:
            return False, f"This commit already passed: {status['target_url']}"
    return True, f"Testing {commit}."


def check(hub, commit, nightly, own_id, attempt, link, now):
    run, why = decide(hub, commit, nightly, own_id, attempt, now)
    print(why)
    # A pending one can be left from a run that died, with that run's link.
    if run and (hub.release_status(commit) or {"state": "pending"})["state"] == "pending":
        hub.set_status(commit, "pending", "Its first release run has not ended yet.", link, CONTEXT)
    return run


def result(hub, commit, nightly, checked, passed, own_id, link):
    """`checked` is False when the check itself failed: nothing was tested, so the commit's
    status stays, and only a nightly comes here, for its issue."""
    if checked and passed:
        old = hub.release_status(commit)
        if old and old["state"] == "failure" and int(old["target_url"].rsplit("/", 1)[1]) > own_id:
            print(f"A later run did not pass, so the commit stays red. Start a new run. {old['target_url']}")
        else:
            hub.set_status(commit, "success", "Every test passed on Linux and macOS.", link, CONTEXT)
        return
    if checked:
        hub.set_status(commit, "failure", "The release run did not pass, or did not finish.", link, CONTEXT)
    if nightly:
        hub.report(f"The nightly run of main at {commit} did not pass: {link}\n\nFix main, or quarantine a flaky test "
                   "under its own issue (documentation/test-suite.md). A job marked `cancelled` ran into its time limit "
                   "or was stopped, which is no failed test.")


def newest_green(hub):
    """Main's newest commit that is green, or "". Only one with a release run can be. GitHub lists the newest 100
    runs, so the one that is named already is looked at too."""
    tested = {hub.named()[1].strip(), *(run["display_title"].partition(" tests of ")[2] for run in hub.release_runs())}
    return next((commit for commit in hub.history() if commit in tested
                 and (hub.release_status(commit) or {}).get("state") == "success"), "")


class Hub(GitHub):
    def history(self):
        """Main's own commits, newest first: a commit that a merge brought in was never main."""
        return self._run(["git", "rev-list", "--first-parent", "origin/main"]).split()

    def release_status(self, commit):
        """The newest one, or None."""
        written = self._api(f"repos/{self.repo}/commits/{commit}/statuses?per_page=100")
        return next((status for status in written if status["context"] == CONTEXT
                     and (status["creator"] or {}).get("login") == WRITER), None)

    def named(self):
        """The branch's commit and what its file says; both empty when there is no branch."""
        old = self._run(["git", "for-each-ref", "--format=%(objectname)", f"refs/remotes/origin/{BRANCH}"]).strip()
        return old, self._run(["git", "show", f"{old}:{FILE}"]) if old else ""

    def name_tested(self, commit):
        """Write `commit` on the branch, unless it stands there. The push is no forced one."""
        if commit and not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError(f"not a full commit id: {commit!r}")
        old, said = self.named()
        content = f"{commit}\n" if commit else ""
        if old and said == content:
            print(f"`{BRANCH}` stays at {commit or 'no version'}.")
            return
        blob = self._run(["git", "hash-object", "-w", "--stdin"], input=content).strip()
        tree = self._run(["git", "mktree"], input=f"100644 blob {blob}\t{FILE}\n").strip()
        text = f"{commit} passed every test" if commit else "No version of main is known to have passed every test"
        author = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (
            ("NAME", WRITER), ("EMAIL", f"{WRITER}@users.noreply.github.com"))}
        new = self._run(["git", "commit-tree", tree, *(["-p", old] if old else []), "-m", text],
                        env={**os.environ, **author}).strip()
        self._run(["git", "push", "origin", f"{new}:refs/heads/{BRANCH}"])
        print(f"`{BRANCH}`: {text}.")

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
    if argv == ["tested"]:
        hub = Hub(env["GITHUB_REPOSITORY"])
        hub.name_tested(newest_green(hub))
        return 0
    hub, commit, nightly = Hub(env["GITHUB_REPOSITORY"]), env["COMMIT"], env["NIGHTLY"] == "true"
    link = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    own_id = int(env["GITHUB_RUN_ID"])
    if argv == ["result"]:
        # Both: GitHub keeps outputs from one attempt to the next.
        passed = env["PASSED"] == "true" and env["RESULT"] == "success"
        result(hub, commit, nightly, env["CHECKED"] == "true", passed, own_id, link)
        return 0
    try:
        run = check(hub, commit, nightly, own_id, int(env["GITHUB_RUN_ATTEMPT"]), link,
                    datetime.now(timezone.utc))
    except Refused as error:
        print(f"::error::{error}")
        return 1
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"run={json.dumps(run)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
