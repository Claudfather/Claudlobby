### Changed — a pull request's macOS job takes about ten minutes at most

It runs the tests that belong to the change, not every test file with a changed file's name somewhere in it. Its log names
what did not fit and counts the other test files that use the change. The nightly runs them. A change that breaks a distant test only on a Mac now shows up at night.
