### Changed — the stacked pull request lesson and the sprint check's label say merge, not rebase

The lesson on stacked pull requests now recovers by setting the child's base to `main`, merging the parent's last state and then the newest `main` into the child branch, and pushing normally, and says what a rebase does there. Where the merge guardrail leaves the method open, it now prefers a merge commit over a rebase-merge for the parent. The sprint check's label for a stale dependency reads "skip until they merge cleanly again".
