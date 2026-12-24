### Fixed — a pull request's macOS job counts what its tests really take

The tests that only a Mac can run now count with the time they take there. One of them takes almost five minutes and
counted as less than a second, so a job planned for about ten minutes took 15. The recorded times of all other tests are new
too, with the tests added since the day before.
