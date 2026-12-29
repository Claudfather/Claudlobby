"""Is finished work actually DELIVERED? (#1745)

Two states in which work is 100% done and 0% delivered, and **neither check
covers the other** — they are different failures of the same chain:

  **branch ahead, no PR.** Committed and pushed, no pull request ever opened.
  Invisible to `gh pr list`, to `brief`, to the plane. The live instance: a
  system-review defect's fix was written, committed and pushed, the issue stayed
  open, and it surfaced only because a manager asked by hand.

  **PR head behind its own branch ref.** A pull request exists and its head
  persisted at an OLDER sha than the branch it tracks — measured across both the
  GraphQL and REST surfaces, two reads each. CI was green on the old code and the
  new commit had no checks at all, so every merge rung answered truthfully about
  a commit that was no longer the tip.

The first is "no PR to look at"; the second is "a PR that is looking at the wrong
commit". A rung covering only one leaves the other whole.

**WHY A READ-SIDE RUNG AND NOT A CHECK IN `report-back.sh`.** That door is
non-blocking by design and runs on every report; a network call there would put
the fleet's reporting path behind GitHub's availability. This runs where reads
already happen and costs the reporting path nothing.

**THE MEMBERSHIP TEST IS EXACT, AND THAT IS THE WHOLE CORRECTNESS ARGUMENT.**
The obvious implementation — list the N most recent PRs and treat any branch not
in that list as having no PR — is wrong in one direction only, and it inflated
the issue's own census from ~1 to 31: a branch whose PR is older than the cap
appears falsely as undelivered. So the bulk list is used only for what it CAN
establish. It can produce a false *no-PR*; it can never produce a false *has-PR*.
Every apparent no-PR branch is therefore confirmed by an exact per-branch query
(`pulls?head=owner:branch&state=all`, which has no cap), and only those. On a
clean estate that is zero or one extra call, so exactness costs almost nothing —
the cap is not a bound on the answer, only on how much of it comes free.

**IT STATES ITS BOUNDS IN ITS OWN OUTPUT** (#1742's rule for windowed readers):
the window, the PR-list cap, how many confirmations it spent, and anything it
skipped. Silence that could mean "clean" or could mean "not looked" is the class
this rung exists to close, so it must not reproduce it one level up.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field

#: Only branches pushed inside this window are candidates. Older ones are
#: indistinguishable from abandoned work by any automatic means -- the issue's
#: own census found 31 no-PR branches of which exactly 1 was recent, and said
#: plainly that "recent" still cannot separate stranded delivery from work
#: legitimately in flight. That judgement stays a human's.
DEFAULT_WINDOW_DAYS = 7

#: How many PRs the ONE bulk list fetches. Raising it makes fewer branches need
#: a confirming call; it never changes the answer, because every apparent no-PR
#: is confirmed exactly (see the module docstring).
DEFAULT_PR_CAP = 400

#: How many open PRs have their head compared with its branch.
OPEN_PR_CAP = 200

#: Hard ceiling on confirming calls, so a repo with a hundred stale branches
#: cannot turn a doctor run into a hundred round trips. Anything past it is
#: REPORTED AS UNCHECKED rather than silently assumed clean -- the one direction
#: this rung must never fail in.
DEFAULT_CONFIRM_CAP = 12

#: Wall-clock budget for the WHOLE RUN, not per repo (#1745 review). Measured on
#: this estate after batching the ref read: 4.1 s for a repo with 147 branches and
#: 5 open PRs, 1.5 s for a smaller one -- so 20 s is roughly five times the worst
#: single repo observed, and as a run-wide cap it truncates nothing legitimate
#: today.
#:
#: PER-REPO WAS THE DEFECT, NOT THE NUMBER. A per-repo budget has no whole-run
#: ceiling: it is `budget x repos`, so the cost a human actually waits through
#: grew with fleet size -- 80 s on a four-repo fleet, worse on a bigger one. The
#: ceiling is what decides whether someone aliases `--no-delivery` into a shell
#: profile, and once aliased the UNCHECKED disclosure is never read again, which
#: makes the opt-out permanent and invisible: the same failure class, one level
#: up, as the stranded work this rung exists to surface.
#:
#: A repo that exceeds it is reported UNCHECKED, never clean, which is the only
#: direction this rung may fail in. Run-wide, that disclosure has to carry one
#: more distinction than it used to -- see `DeliveryFindings.checked`.
DEFAULT_BUDGET_S = 20.0


@dataclass
class DeliveryFindings:
    """What the check found, and what it could not reach."""

    no_pr: list[str] = field(default_factory=list)          # branch names
    stale_pr_head: list[str] = field(default_factory=list)  # "#N branch pr=.. ref=.."
    unchecked: list[str] = field(default_factory=list)      # branches past the cap
    #: What this check could not establish, and why, one reason each. A required
    #: check that did not finish is no clean answer, whatever else was found.
    incomplete: list[str] = field(default_factory=list)
    #: Asides that take nothing away from the answer.
    notes: list[str] = field(default_factory=list)
    confirmations: int = 0
    #: Open PRs whose branch is in a fork: this check is about this repo's own.
    from_forks: int = 0
    pr_cap: int = DEFAULT_PR_CAP
    window_days: int = DEFAULT_WINDOW_DAYS
    #: False when the whole-run budget was already spent before this repo was
    #: examined at all. Under a per-repo budget this state could not arise --
    #: every repo got its own clock, so "ran out" always meant "ran out PARTWAY
    #: THROUGH this repo" and `unchecked` told the whole story. Run-wide, a repo
    #: can be reached with nothing left, and that is a different fact from one
    #: examined and found clean. Collapsing them would report a repo nobody
    #: looked at as having no undelivered work.
    checked: bool = True

    @property
    def complete(self) -> bool:
        """The repo was reached and every required check on it finished."""
        return self.checked and not (self.unchecked or self.incomplete)

    @property
    def clean(self) -> bool:
        """FULLY examined and found nothing. Absence of findings from a check
        that did not run -- or did not finish -- is the one reading this rung
        may never produce."""
        return self.complete and not (self.no_pr or self.stale_pr_head)

    def miss(self, reason: str) -> None:
        if reason not in self.incomplete:
            self.incomplete.append(reason)

    def bound_line(self) -> str:
        """The bounds, always, whatever the verdict (#1742)."""
        if not self.checked:
            return ("NOT CHECKED -- whole-run budget spent before this repo was "
                    "examined; no answer either way")
        bits = [f"window {self.window_days}d",
                f"PR-list cap {self.pr_cap}",
                f"{self.confirmations} exact confirmation(s)"]
        if self.from_forks:
            bits.append(f"{self.from_forks} open PR(s) from forks not compared")
        if self.unchecked:
            bits.append(f"{len(self.unchecked)} branch(es) UNCHECKED — not a clean "
                        "answer for those")
        if self.incomplete:
            bits.append("NOT CHECKED: " + ", ".join(self.incomplete))
        return "; ".join(bits)


def _spent(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _sh(argv: list[str], cwd: str | None = None, timeout: float = 20.0,
        deadline: float | None = None) -> tuple[int, str]:
    """One command, given no more time than the run has left. Past the deadline
    it is not started, and answers like any other command that failed."""
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return 127, ""
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def _open_prs(repo: str, deadline: float | None = None) -> tuple[list[dict], str | None]:
    """Every OPEN pr with its head ref AND head oid — one call, both halves of
    the stale-head comparison."""
    rc, out = _sh(["gh", "pr", "list", "--repo", repo, "--state", "open",
                   "--limit", str(OPEN_PR_CAP),
                   "--json", "number,headRefName,headRefOid,isCrossRepository"],
                  deadline=deadline)
    if rc != 0 or not out:
        return [], "open PRs could not be listed"
    try:
        return json.loads(out), None
    except json.JSONDecodeError:
        return [], "the open PR list could not be read"


def _all_branch_refs(repo: str, deadline: float | None = None
                     ) -> tuple[dict[str, str], str | None]:
    """EVERY branch ref -> sha in ONE call.

    The obvious shape asks `git/ref/heads/<branch>` per open PR, and that makes
    the rung's cost scale with the number of open pull requests: measured, 2.5 s
    for five PRs on this estate, so a repo with thirty would spend ~15 s here
    alone and the rung would be skipped — which is the failure mode a costly
    health check actually has. `git/matching-refs/heads` returns all of them at
    once (147 refs, 1.0 s measured), so the comparison becomes O(1) in open PRs.
    """
    rc, out = _sh(["gh", "api", f"repos/{repo}/git/matching-refs/heads",
                   "--jq", ".[] | [.ref, .object.sha] | @tsv"], timeout=30.0,
                  deadline=deadline)
    if rc != 0 or not out:
        return {}, "the branches on GitHub could not be read"
    refs: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0].startswith("refs/heads/"):
            refs[parts[0][len("refs/heads/"):]] = parts[1]
    return refs, None


def _branches_with_any_pr(repo: str, cap: int, deadline: float | None = None
                          ) -> tuple[set[str], str | None]:
    """Head refs of the most recent `cap` PRs, ANY state. Establishes has-PR
    only — never absence (see the module docstring)."""
    rc, out = _sh(["gh", "pr", "list", "--repo", repo, "--state", "all",
                   "--limit", str(cap), "--json", "headRefName"],
                  deadline=deadline)
    if rc != 0 or not out:
        return set(), f"could not list PRs for {repo}"
    try:
        return {r["headRefName"] for r in json.loads(out)}, None
    except (json.JSONDecodeError, KeyError, TypeError):
        return set(), f"unreadable PR list for {repo}"


def _has_pr_exactly(repo: str, branch: str, deadline: float | None = None
                    ) -> bool | None:
    """THE exact membership test: uncapped, per branch. None = unreachable,
    which is reported as unchecked rather than resolved either way."""
    owner = repo.split("/", 1)[0]
    rc, out = _sh(["gh", "api",
                   f"repos/{repo}/pulls?head={owner}:{branch}&state=all",
                   "--jq", "length"], deadline=deadline)
    if rc != 0 or not out.isdigit():
        return None
    return int(out) > 0


def check_repo(repo: str, checkout: str, *, default_branch: str | None = None,
               window_days: int = DEFAULT_WINDOW_DAYS,
               pr_cap: int = DEFAULT_PR_CAP,
               confirm_cap: int = DEFAULT_CONFIRM_CAP,
               budget_s: float = DEFAULT_BUDGET_S,
               deadline: float | None = None) -> DeliveryFindings:
    """Both halves for one repo. Local git where possible, network only where
    the answer genuinely lives on GitHub. Without `default_branch` it is the one
    the checkout knows for its origin, else `main`.

    `deadline` is a `time.monotonic()` instant SHARED across every repo in a
    run, which is how the caller bounds the whole run rather than each repo
    (#1745 review). Omitted, this repo gets its own `budget_s` clock -- the
    standalone behaviour, and what every direct caller and test relies on.

    A repo reached with the shared deadline already spent returns immediately
    with `checked=False` and makes NO network calls: spending the network on a
    repo that cannot be finished buys nothing, and the honest answer for it is
    that it was not looked at. One that the deadline stops part-way keeps what
    it found and says what it did not get to: every command gets only the time
    that is left, and none starts after it."""
    shared = deadline is not None
    if deadline is None:
        deadline = time.monotonic() + budget_s
    # Only under a SHARED deadline: "reached with nothing left" is a whole-run
    # state. A standalone caller passing budget_s=0 gave THIS repo a degenerate
    # clock, which is a different fact: a repo examined in part.
    if shared and _spent(deadline):
        f = DeliveryFindings(pr_cap=pr_cap, window_days=window_days, checked=False)
        f.notes.append(f"{repo}: not checked — whole-run budget spent before "
                       "reaching it")
        return f
    f = DeliveryFindings(pr_cap=pr_cap, window_days=window_days)

    def miss(reason: str) -> None:
        f.miss(reason + (" (time budget spent)" if _spent(deadline) else ""))

    # --- half 2: an open PR whose head is behind its branch ref --------------
    # ONE call gives every open PR's head ref and oid; the branch's own tip comes
    # from the same list's ref name resolved against the remote, so the
    # comparison is between two values GitHub itself reports.
    prs, note = _open_prs(repo, deadline)
    all_refs, ref_note = _all_branch_refs(repo, deadline) if prs else ({}, None)
    if note or ref_note:
        miss(f"{note or ref_note}, so no PR head was compared with its branch")
        prs = []
    if len(prs) >= OPEN_PR_CAP:
        f.miss(f"only the newest {OPEN_PR_CAP} open PRs were compared")
    uncompared: list[str] = []
    for pr in prs:
        if pr.get("isCrossRepository"):
            f.from_forks += 1
            continue
        branch, head = pr.get("headRefName"), pr.get("headRefOid")
        ref = all_refs.get(branch)
        if not head or not ref:
            uncompared.append(f"#{pr.get('number')}")
        elif ref != head:
            f.stale_pr_head.append(
                f"#{pr.get('number')} {branch}: PR head {head[:12]} != branch ref "
                f"{ref[:12]} — rungs anchored to the PR head would verify the "
                f"wrong commit")
    if uncompared:
        more = f" (+{len(uncompared) - 3} more)" if len(uncompared) > 3 else ""
        f.miss(f"no branch in this repo to compare with PR {' '.join(uncompared[:3])}{more}")

    # --- half 1: a branch ahead of the default branch with no PR ------------
    if not checkout:
        f.miss("no local checkout, so no branch without a PR was looked for")
        return f
    rc, out = _sh(["git", "for-each-ref", "--format=%(refname:short) %(committerdate:unix)",
                   f"refs/remotes/origin"], cwd=checkout, deadline=deadline)
    if rc != 0:
        miss("the checkout's branches could not be listed, so no branch without "
             "a PR was looked for")
        return f
    if default_branch is None:
        rc, head = _sh(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                       cwd=checkout, deadline=deadline)
        default_branch = head.removeprefix("origin/") if rc == 0 and head else "main"
    cutoff = time.time() - window_days * 86400
    recent: list[str] = []
    for line in out.splitlines():
        parts = line.rsplit(" ", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        name, when = parts[0], int(parts[1])
        short = name.split("/", 1)[1] if "/" in name else name
        if short in (default_branch, "HEAD") or when < cutoff:
            continue
        # Ahead of the default branch? Local, no network.
        rc2, cnt = _sh(["git", "rev-list", "--count",
                        f"origin/{default_branch}..{name}"], cwd=checkout, deadline=deadline)
        if rc2 != 0 or not cnt.isdigit():
            f.unchecked.append(short)
            miss(f"branches could not be compared with origin/{default_branch}")
            continue
        if int(cnt) == 0:
            continue
        # Claudlobby's `tested` names the newest version that passed every test. It has a history
        # of its own and never gets a PR. A branch of that name with work on it shares main's.
        if short == "tested" and _sh(["git", "merge-base", f"origin/{default_branch}", name],
                                     cwd=checkout, deadline=deadline)[0] == 1:
            continue
        recent.append(short)

    known, note = _branches_with_any_pr(repo, pr_cap, deadline)
    if note:
        # Costs calls, not the answer: every branch is then confirmed by itself.
        f.notes.append(note)
    for branch in (b for b in recent if b not in known):
        if _spent(deadline):
            f.unchecked.append(branch)
            miss("branches were left without a PR lookup")
            continue
        if f.confirmations >= confirm_cap:
            f.unchecked.append(branch)
            f.miss(f"only {confirm_cap} branches get an exact PR lookup in one run")
            continue
        f.confirmations += 1
        exact = _has_pr_exactly(repo, branch, deadline)
        if exact is None:
            f.unchecked.append(branch)
            miss("an exact PR lookup did not answer")
        elif not exact:
            f.no_pr.append(branch)
    return f
