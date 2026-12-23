### Changed — a pull request's macOS job takes about ten minutes at most

It runs the tests that belong to the change, not every test file with a changed file's name somewhere in it. Its log names what
is left to the nightly. A change that breaks a distant test only on a Mac now shows up at night.
