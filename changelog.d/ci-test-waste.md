### Changed — CI's test jobs no longer delete their temporary files before they finish

A passed test session deletes the directory that held every test's files. On CI
that took a Linux shard up to 80 seconds, and the time was charged to whichever
test ran last, so a trivial test looked like the slowest one. GitHub discards the
runner anyway, so `test.yml` now sets `CLAUDLOBBY_TEST_DISPOSABLE_HOST=1` and the
session leaves the files where they are. Local runs, and the
`pytest` job on main, still clean up after themselves.
