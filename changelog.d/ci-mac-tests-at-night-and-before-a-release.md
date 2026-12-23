### Changed — main's macOS tests run at night and before a release

Main's runs after a merge are Linux only, and their commit status is now `linux tests on main`. The nightly and
`gh workflow run release-tests.yml --ref main -f commit=<full id>` run everything, macOS included, on one exact commit
and write the status `release tests` on it. The suite in one process has a workflow of its own.
