### Changed — main's test runs take turns, and each one tests macOS

A run on main now finishes before the next one starts, and only the newest push
waits, so nobody has to cancel older runs by hand. Every push to main runs the macOS
tests: a run used to skip them when its own pull request had passed them, which could
leave an earlier merge untested on macOS when its run was replaced.
