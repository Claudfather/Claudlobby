---
title: Squash-merging a stacked PR's parent leaves its commits on the child
description: Squash-merging the parent of a stacked PR leaves its commits on the child. Update the child by merging the parent's last state and then main, not by rebasing.
---

Stacked PRs — where PR-B is opened against PR-A's branch (not main) — work well for incremental review, but interact badly with squash-merge.

**The failure mode:**

1. PR-A is opened: `feature/A` ← `main`. Has 3 commits.
2. PR-B is opened on top: `feature/B` ← `feature/A`. Has 2 commits.
3. PR-A is squash-merged. Main now has 1 squashed commit `[A]`. The 3 original commits are *not* in main's history.
4. PR-B is rebased onto main to update.
5. The rebase meets the 3 original PR-A commits again, as they are not in main's history. Where they build on one another, git stops with a conflict at the first; where each changes its own place, git drops them as already applied.
6. Finished either way, the branch is rewritten: pushing it takes a forced push, and the commit a review named is no longer on it.

**Recovery:**

- Set PR-B's base to `main` (`gh pr edit N --base main`); it does not move by itself while `feature/A` exists. Merge the last state of `feature/A` into `feature/B`, then the newest `main`, and push normally: PR-B's diff then shows only its own change. Where PR-B changed PR-A's lines, or lines right beside them, the merge of `main` stops with a conflict, and PR-B's side is right unless `main` has changed them since PR-A's merge. The commit list still names PR-A's 3 commits; squash-merging PR-B puts one commit on main.
- Or close PR-B, open a new PR with just the 2 commits against main.

**Prevention:**

- Where the merge guardrail leaves the method open, prefer a **merge commit** for the parent (keeps the 3 original commits in main's history; a rebase-merge adds them under new ids).
- Or coordinate: merge PR-A first, update PR-B as under Recovery, then merge PR-B. Don't merge in the wrong order.

**What to flag in review:**

- A PR opened against a feature branch (not main) → confirm the merge plan with the author. If the parent will squash-merge, say that the child is updated afterwards as under Recovery.
