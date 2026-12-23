### Changed — a manager sends a pull request behind main to a merge, not a rebase

The orchestration decision table's three rows for a pull request that fell behind main now say the same thing: the author merges the newest main into the branch and pushes normally. A rebase needs a forced push, which `no-destructive-git` forbids without a person's word. Where a review is in flight or done, the reviewer reads what changed and names the new head in the verdict.
