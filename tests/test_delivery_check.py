"""#1745: is finished work actually delivered? — and can this rung ever go RED?

**THE CONTROL PROBLEM THIS FILE EXISTS FOR.** On a clean estate the rung reports
nothing, so a test that merely runs it and sees "clean" is a control that cannot
fail: it would pass identically against a rung that returns early, queries the
wrong thing, or was deleted. Every positive here is therefore CONSTRUCTED — the
branch-ahead-with-no-PR state and the PR-head-behind-its-branch state are both
built deliberately and the rung is asserted to FIRE on each.

The GitHub half is stubbed at the ONE subprocess seam (`delivery._sh`), because
the states being tested are states of a remote that cannot be created in a test.
What is NOT stubbed is the local git half: real branches in a real repository,
so "ahead of the default branch" is answered by git itself.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import delivery


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, check=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                               "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd)})


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A real repo with a real `origin/main` and a real branch ahead of it."""
    remote = tmp_path / "remote.git"; remote.mkdir()
    _git(remote, "init", "-q", "--bare", "-b", "main")
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True,
                   capture_output=True)
    _git(work, "config", "user.email", "t@t"); _git(work, "config", "user.name", "t")
    (work / "base.md").write_text("base\n")
    _git(work, "add", "-A"); _git(work, "commit", "-qm", "base")
    _git(work, "push", "-q", "origin", "main")
    # THE CONSTRUCTED STATE: a branch ahead of main, pushed, no PR.
    _git(work, "checkout", "-q", "-b", "feat/stranded")
    (work / "delivered.md").write_text("finished work nobody can see\n")
    _git(work, "add", "-A"); _git(work, "commit", "-qm", "the work")
    _git(work, "push", "-q", "origin", "feat/stranded")
    _git(work, "checkout", "-q", "main")
    _git(work, "fetch", "-q", "origin")
    return work


def _stub(monkeypatch, *, open_prs=(), all_pr_branches=(), exact=None, refs=None,
          calls=None):
    """Stub the ONE subprocess seam. Real `git` passes through, so the local half
    is genuinely exercised; only `gh` is answered."""
    real = delivery._sh

    def fake(argv, cwd=None, timeout=20.0, deadline=None):
        if calls is not None:
            calls.append(tuple(argv))
        if argv[0] != "gh":
            return real(argv, cwd=cwd, timeout=timeout, deadline=deadline)
        if "pr" in argv and "list" in argv and "open" in argv:
            return 0, json.dumps(list(open_prs))
        if "pr" in argv and "list" in argv:
            return 0, json.dumps([{"headRefName": b} for b in all_pr_branches])
        if "git/matching-refs/heads" in " ".join(argv):
            # The BATCHED shape: one call, TSV of `refs/heads/<branch>\t<sha>`.
            # This stub previously answered the per-PR `git/ref/heads/<branch>`
            # form and failed when the implementation batched — which is the
            # test noticing an API change rather than a defect, and is why the
            # stub sits at one seam instead of mocking a client.
            if not refs:
                return 1, ""
            return 0, "\n".join(f"refs/heads/{b}\t{sha}" for b, sha in refs.items())
        if "pulls?head=" in " ".join(argv):
            if exact is None:
                return 1, ""
            return 0, str(exact)
        return real(argv, cwd=cwd, timeout=timeout, deadline=deadline)

    monkeypatch.setattr(delivery, "_sh", fake)


class TestItCanGoRed:
    """The positives, constructed. If these ever stop failing on a broken rung
    the rung has become decorative."""

    def test_a_branch_ahead_with_NO_PR_is_reported(self, checkout, monkeypatch):
        # Bulk list knows nothing about it AND the exact query confirms zero PRs.
        _stub(monkeypatch, all_pr_branches=["some/other"], exact=0)
        f = delivery.check_repo("o/r", str(checkout))
        assert "feat/stranded" in f.no_pr, f
        assert not f.clean, "the rung reported clean on a stranded branch"

    @pytest.mark.parametrize("from_main", [False, True], ids=["its-own-history", "work-on-main"])
    def test_the_branch_that_names_the_tested_version_is_no_stranded_work(self, checkout, monkeypatch, from_main):
        _git(checkout, "checkout", "-q", *(["-b", "tested"] if from_main else ["--orphan", "tested"]))
        _git(checkout, "commit", "-q", "--allow-empty", "-m", "named")
        _git(checkout, "push", "-q", "origin", "tested")
        _stub(monkeypatch, all_pr_branches=["some/other"], exact=0)
        found = delivery.check_repo("o/r", str(checkout)).no_pr
        assert "feat/stranded" in found and ("tested" in found) is from_main

    def test_a_PR_head_BEHIND_its_branch_ref_is_reported(self, checkout, monkeypatch):
        _stub(monkeypatch,
              open_prs=[{"number": 42, "headRefName": "feat/stranded",
                         "headRefOid": "a" * 40}],
              all_pr_branches=["feat/stranded"],
              refs={"feat/stranded": "b" * 40})
        f = delivery.check_repo("o/r", str(checkout))
        assert f.stale_pr_head, f
        assert "#42" in f.stale_pr_head[0] and "wrong commit" in f.stale_pr_head[0]
        assert not f.clean

    def test_the_two_halves_are_independent(self, checkout, monkeypatch):
        """Neither covers the other, so a rung that found only one would pass a
        test written for the other. Here the PR head matches (half 2 clean) while
        the branch has no PR (half 1 fires)."""
        _stub(monkeypatch,
              open_prs=[{"number": 7, "headRefName": "other/branch",
                         "headRefOid": "c" * 40}],
              all_pr_branches=["other/branch"], exact=0,
              refs={"other/branch": "c" * 40})
        f = delivery.check_repo("o/r", str(checkout))
        assert not f.stale_pr_head, "half 2 should be clean here"
        assert "feat/stranded" in f.no_pr, "half 1 should fire here"


class TestTheCensusArtifactIsNotShipped:
    """#1745's own census inflated 1 -> 31 by treating "not in the most recent
    400 PRs" as "has no PR". The bulk list can produce a false NO-PR and can
    never produce a false HAS-PR, so every apparent no-PR is confirmed exactly."""

    def test_a_branch_whose_PR_is_older_than_the_cap_is_NOT_reported(
            self, checkout, monkeypatch):
        # The artifact exactly: absent from the bulk list, but the exact query
        # finds a PR. A rung with the bug reports this branch as undelivered.
        calls: list[tuple] = []
        _stub(monkeypatch, all_pr_branches=[], exact=1, calls=calls)
        f = delivery.check_repo("o/r", str(checkout))
        assert f.no_pr == [], (
            "a branch whose PR is older than the bulk cap was reported as having "
            "no PR — this is the artifact that inflated the issue's census 1->31")
        assert f.confirmations == 1, "the exact query must actually have been made"
        assert any("pulls?head=" in " ".join(c) for c in calls), calls

    def test_an_unreachable_exact_query_is_UNCHECKED_not_clean(
            self, checkout, monkeypatch):
        _stub(monkeypatch, all_pr_branches=[], exact=None)
        f = delivery.check_repo("o/r", str(checkout))
        assert f.no_pr == [], "an unreachable query must not be read as no-PR"
        assert "feat/stranded" in f.unchecked, (
            "nor as clean — unreachable is its own answer")


class TestItStatesItsBounds:
    """#1742's rule: silence that could mean clean or could mean not-looked is
    the class this rung closes, so it must not reproduce it one level up."""

    def test_the_bound_line_names_the_window_cap_and_confirmations(
            self, checkout, monkeypatch):
        _stub(monkeypatch, all_pr_branches=[], exact=1)
        f = delivery.check_repo("o/r", str(checkout))
        line = f.bound_line()
        assert "window 7d" in line and "cap 400" in line, line
        assert "confirmation" in line, line

    def test_past_the_confirm_cap_branches_are_UNCHECKED_and_the_bound_says_so(
            self, checkout, monkeypatch):
        _stub(monkeypatch, all_pr_branches=[], exact=0)
        f = delivery.check_repo("o/r", str(checkout), confirm_cap=0)
        assert f.no_pr == [], "with no confirmations spent nothing can be asserted"
        assert f.unchecked == ["feat/stranded"]
        assert "UNCHECKED" in f.bound_line(), f.bound_line()
        assert "not a clean answer" in f.bound_line()


class TestItIsCheapWhereItCanBe:
    def test_the_branch_half_makes_no_network_call_per_branch(
            self, checkout, monkeypatch):
        """Ahead-of-default is answered by local git. Only the has-PR question
        costs a round trip, and only for apparent no-PR branches."""
        calls: list[tuple] = []
        _stub(monkeypatch, all_pr_branches=["feat/stranded"], calls=calls)
        delivery.check_repo("o/r", str(checkout))
        gh = [c for c in calls if c[0] == "gh"]
        assert not any("pulls?head=" in " ".join(c) for c in gh), (
            "a branch already known to have a PR must cost no confirmation")
        assert len(gh) <= 2, f"more bulk calls than necessary: {gh}"


def test_the_time_budget_fires_and_reports_UNCHECKED_not_clean(checkout, monkeypatch):
    """The budget exists so a large repo cannot make `doctor` slow enough to be
    skipped — which is the failure mode a costly health check actually has. It
    must report what it left out, the only direction this rung may fail in."""
    _stub(monkeypatch, all_pr_branches=[], exact=0)
    f = delivery.check_repo("o/r", str(checkout), budget_s=0.0)
    assert f.no_pr == [], "a spent budget must not report a no-PR verdict"
    assert not f.complete and not f.clean
    assert "NOT CHECKED" in f.bound_line() and "time budget spent" in f.bound_line()


class TestAnUnfinishedCheckIsNoCleanAnswer:
    """#4144: each required check that did not finish is named, one at a time."""

    PR = {"number": 42, "headRefName": "feat/stranded", "headRefOid": "a" * 40}

    def _refuse(self, monkeypatch, *words, code=1):
        """On top of `_stub`: the command holding all of *words* fails."""
        under = delivery._sh
        monkeypatch.setattr(delivery, "_sh", lambda argv, **kw: (
            (code, "") if all(w in " ".join(argv) for w in words) else under(argv, **kw)))

    def test_no_checkout(self, monkeypatch):
        _stub(monkeypatch)
        f = delivery.check_repo("o/r", "")
        assert not f.clean and len(f.incomplete) == 1
        assert "no local checkout" in f.bound_line()

    def test_no_open_pr_list(self, checkout, monkeypatch):
        _stub(monkeypatch, all_pr_branches=["feat/stranded"])
        self._refuse(monkeypatch, "gh pr list", "open")
        f = delivery.check_repo("o/r", str(checkout))
        assert not f.clean and len(f.incomplete) == 1
        assert "open PRs could not be listed" in f.bound_line()

    def test_no_branch_refs_keeps_what_the_other_half_found(self, checkout, monkeypatch):
        _stub(monkeypatch, open_prs=[self.PR], exact=0, refs=None)
        f = delivery.check_repo("o/r", str(checkout))
        assert f.no_pr == ["feat/stranded"] and not f.complete
        assert "branches on GitHub could not be read" in f.bound_line()

    def test_one_pr_without_a_branch_to_compare(self, checkout, monkeypatch):
        _stub(monkeypatch, open_prs=[self.PR], all_pr_branches=["feat/stranded"],
              refs={"other": "b" * 40})
        f = delivery.check_repo("o/r", str(checkout))
        assert not f.clean and "#42" in f.bound_line()

    def test_a_pr_from_a_fork_is_counted_and_takes_nothing_away(self, checkout, monkeypatch):
        """Its branch is not in this repository, also when one here has its name."""
        _stub(monkeypatch, open_prs=[{**self.PR, "isCrossRepository": True}],
              all_pr_branches=["feat/stranded"], refs={"feat/stranded": "b" * 40})
        f = delivery.check_repo("o/r", str(checkout))
        assert f.clean and "1 open PR(s) from forks not compared" in f.bound_line(), f

    def test_more_open_prs_than_it_lists(self, checkout, monkeypatch):
        monkeypatch.setattr(delivery, "OPEN_PR_CAP", 1)
        _stub(monkeypatch, open_prs=[self.PR], all_pr_branches=["feat/stranded"],
              refs={"feat/stranded": "a" * 40})
        f = delivery.check_repo("o/r", str(checkout))
        assert not f.clean and "only the newest 1 open PRs" in f.bound_line()

    def test_a_default_branch_of_another_name_is_no_gap(self, checkout, monkeypatch):
        _git(checkout.parent / "remote.git", "branch", "-m", "main", "trunk")
        _git(checkout, "fetch", "-q", "--prune", "origin")
        _git(checkout, "remote", "set-head", "origin", "trunk")
        _stub(monkeypatch, exact=0)
        f = delivery.check_repo("o/r", str(checkout))
        assert f.complete and f.no_pr == ["feat/stranded"], f

    def test_no_branch_list_keeps_a_stale_head(self, checkout, monkeypatch):
        _stub(monkeypatch, open_prs=[self.PR], refs={"feat/stranded": "b" * 40})
        self._refuse(monkeypatch, "for-each-ref")
        f = delivery.check_repo("o/r", str(checkout))
        assert f.stale_pr_head and not f.complete
        assert "branches could not be listed" in f.bound_line()

    def test_a_branch_that_cannot_be_compared_with_the_default_branch(self, checkout, monkeypatch):
        _stub(monkeypatch)
        f = delivery.check_repo("o/r", str(checkout), default_branch="absent")
        assert "feat/stranded" in f.unchecked and not f.clean
        assert "origin/absent" in f.bound_line()

    def test_a_failed_bulk_list_that_exact_lookups_make_good_is_clean(self, checkout, monkeypatch):
        _stub(monkeypatch, exact=1)
        self._refuse(monkeypatch, "gh pr list", "all")
        f = delivery.check_repo("o/r", str(checkout))
        assert f.clean and f.confirmations == 1 and f.notes, f


class TestEveryCommandGetsOnlyTheTimeThatIsLeft:
    """#4144: one clock over all commands. Each fake command takes `cost`
    seconds of a fake clock, or is cut off at its own limit."""

    def _clock(self, monkeypatch, cost):
        now, ran = [100.0], []

        def run(argv, *, timeout, **kw):
            line = " ".join(argv)
            took = next((s for word, s in cost.items() if word in line), 0.1)
            ran.append((line, timeout))
            now[0] += min(took, timeout)
            if took > timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            if argv[0] == "git":
                out = (f"origin/feat/one {int(time.time())}\norigin/feat/two {int(time.time())}"
                       if "for-each-ref" in argv else "1")
            elif "matching-refs" in line:
                out = "refs/heads/feat/one\t" + "b" * 40
            elif "open" in argv:
                out = json.dumps([{"number": 7, "headRefName": "feat/one", "headRefOid": "a" * 40}])
            else:
                out = "[]" if "list" in argv else "0"
            return SimpleNamespace(returncode=0, stdout=out)

        monkeypatch.setattr(delivery, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
        monkeypatch.setattr(delivery, "subprocess", SimpleNamespace(
            run=run, SubprocessError=subprocess.SubprocessError))
        return now, ran

    def test_spent_during_the_ref_lookup(self, monkeypatch):
        now, ran = self._clock(monkeypatch, {"gh pr list": 4.0, "matching-refs": 60.0})
        f = delivery.check_repo("o/r", "/checkout", deadline=105.0)
        assert [limit for _, limit in ran] == [5.0, 1.0], ran
        assert now[0] == 105.0, "nothing may run past the shared deadline"
        assert f.checked and not f.complete and "time budget spent" in f.bound_line()
        after = delivery.check_repo("o/next", "/checkout", deadline=105.0)
        assert not after.checked and len(ran) == 2

    def test_spent_during_the_branch_listing(self, monkeypatch):
        now, ran = self._clock(monkeypatch, {"rev-list": 3.0})
        f = delivery.check_repo("o/r", "/checkout", deadline=105.0)
        assert now[0] == 105.0 and "rev-list" in ran[-1][0], ran
        assert f.stale_pr_head, "what was found before the deadline must survive"
        assert sorted(f.unchecked) == ["feat/one", "feat/two"] and f.no_pr == []


class TestTheBudgetIsWholeRunNotPerRepo:
    """#1745 review. A per-repo budget has no run-wide ceiling — it is
    `budget x repos`, so the wait grew with fleet size and the ceiling is what
    gets `--no-delivery` aliased permanently.

    Run-wide costs one thing a per-repo clock did not: the budget can now be
    spent BEFORE a repo is examined at all, which is a different fact from a
    repo examined and found clean. These pin that the difference survives.
    """

    def test_a_repo_reached_with_the_shared_deadline_spent_is_NOT_CHECKED(
            self, checkout, monkeypatch):
        import time
        calls: list[tuple] = []
        _stub(monkeypatch, all_pr_branches=[], exact=0, calls=calls)
        f = delivery.check_repo("o/r", str(checkout),
                                deadline=time.monotonic() - 1.0)
        assert f.checked is False, "a repo the run never reached must say so"
        assert not any(c[0] == "gh" for c in calls), (
            "a repo that cannot be finished must not spend network on the "
            f"attempt: {calls}")
        assert "not checked" in " ".join(f.notes).lower(), f.notes
        assert "NOT CHECKED" in f.bound_line(), f.bound_line()

    def test_an_unreached_repo_is_NOT_reported_clean(self, checkout, monkeypatch):
        """The collapse this field exists to prevent: no findings from a check
        that never ran reads identically to no findings from one that did."""
        import time
        _stub(monkeypatch, all_pr_branches=[], exact=0)
        f = delivery.check_repo("o/r", str(checkout),
                                deadline=time.monotonic() - 1.0)
        assert f.no_pr == [] and f.stale_pr_head == []
        assert not f.clean, (
            "a repo nobody looked at reported CLEAN — absence of findings from "
            "a check that did not run is the one answer this rung may not give")

    def test_a_live_shared_deadline_still_checks_normally(self, checkout,
                                                          monkeypatch):
        """Positive control: the not-checked path must not fire whenever a
        deadline is merely PRESENT, or every repo in a real run goes dark."""
        import time
        _stub(monkeypatch, all_pr_branches=[], exact=0)
        f = delivery.check_repo("o/r", str(checkout),
                                deadline=time.monotonic() + 60.0)
        assert f.checked is True
        assert f.no_pr == ["feat/stranded"], (
            "the constructed stranded branch was not found with budget to "
            f"spare: {f}")

    def test_omitting_the_deadline_keeps_the_standalone_clock(self, checkout,
                                                              monkeypatch):
        """The standalone path is unchanged: a caller that passes no deadline
        gets its own budget, and a spent one reports the checks it left out
        rather than the whole repo as not-reached."""
        _stub(monkeypatch, all_pr_branches=[], exact=0)
        f = delivery.check_repo("o/r", str(checkout), budget_s=0.0)
        assert f.checked is True, (
            "a degenerate standalone budget must not be reported as a repo the "
            "run never reached — that is a whole-run state")
        assert f.incomplete, "a spent standalone budget was not reported"
