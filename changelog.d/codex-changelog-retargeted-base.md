### Fixed — queued Changelog checks follow a change of base branch

If a pull request changes its target while a check waits, the check now uses the
new target for the same head commit. This keeps entries already on that branch
out of the pull request's diff.
