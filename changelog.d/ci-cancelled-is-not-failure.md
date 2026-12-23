### Fixed — a cancelled test run no longer reads as a failed one

When a newer push, a merge or a person cancelled a pull request's test run, its
unfinished summary checks usually still ran and read "failure". They now read
"cancelled", which is not a pass either. The macOS one then shows as
`matrix.macos-ci-not-selected`, as it does when macOS is skipped. A group that
fails or runs out of time still fails them.
