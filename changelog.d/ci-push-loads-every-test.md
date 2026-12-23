### Added — the check before a push loads every test file

`python3 bin/test-local.py --push` now finds a test file that no longer loads, such as one that imports a renamed
helper, and names the file and the missing name. One that doesn't load on the base branch either, for the same
reason, is named and doesn't refuse the push. A changed file with many tests whose time isn't known no longer
counts as quick, and the comparison with the base branch runs the tests the same way.
