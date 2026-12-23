### Fixed — tests that start a web server no longer wait 35 seconds on GitHub's Macs

Python's web server looks up the name of the address it listens on, and GitHub's Macs
take 35 seconds to give up on 127.0.0.1. No test reads that name, so the lookup is
skipped in tests.

The test that a bot's start holds its lock no longer reads a file its shell has created
but not yet written. The shell now moves the finished file into place.

A Mac half of the suite may take 70 minutes instead of 50, and main's `pytest` job 120
instead of 90. A day of new tests had brought one half to its limit, with every test that
ran passing.
