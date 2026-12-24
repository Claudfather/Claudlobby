### Added — `bin/test-local.py` runs a few tests in a disposable export and cleans up after itself

Running a few tests locally meant seven hand steps (export, index, Python 3.11 venv, editable install, prepare resources, scratch HOME/TMPDIR and PATH, cleanup), and a missed cleanup filled a developer's disk. `python3 bin/test-local.py [pytest args]` does them, runs the named tests or the test files changed against `origin/main`, says that CI runs the full suite, and removes its export and venv whatever happens.
