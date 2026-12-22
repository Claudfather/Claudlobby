### Changed — main's test runs take turns, and each one tests macOS

A run on main now finishes before the next one starts, and only the newest push
waits, so nobody has to cancel older runs by hand. Every push to main runs the macOS
tests: a run used to skip them when its own pull request had passed them, which could
leave an earlier merge untested on macOS when its run was replaced.

Main's `pytest` job, the whole suite on Linux with Python 3.11, now runs four tests at a
time on a push. Every night it runs in one process, and a failure there is reported with
the nightly macOS ones: a test that fails only after another one shows up in that run.
