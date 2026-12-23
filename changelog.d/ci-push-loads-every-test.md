### Added — the check before a push loads every test file

`python3 bin/test-local.py --push` now finds a test file that no longer loads, such as one that imports a renamed
helper, and names the file and the missing name. One that doesn't load on the base branch either, with the same
error, is named and doesn't refuse the push. Tests in a changed file whose time isn't known now count as long as the
others there, and the comparison with the base branch runs tests with the same options. A
branch's own changed test files now run before those that only name a changed file, and each group says what it did not
finish. The check now needs 1.7 GB of free disk to run more than the pinned lists, measured on a larger change.
