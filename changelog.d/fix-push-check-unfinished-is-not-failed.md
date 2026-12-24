### Fixed — the check before a push no longer reads "not ready" only because a computer is slow (#3770)

With `python3 bin/test-local.py --push`, a part that runs out of time is now unfinished, not failed, as with `--hook`; a test that failed before the cut still refuses the push. The line for unfinished pinned lists names `python3 bin/test-local.py --pins`, and the new `--limit SECONDS` gives the tests longer (1 or more). When no test ran to its end, a line says so.
