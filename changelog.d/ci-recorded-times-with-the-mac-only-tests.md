### Fixed — a pull request's macOS job counts what its tests really take

Two things made a job planned for about ten minutes take 15: the recorded times were out of date, and a test that only a Mac
can run counted as less than a second and takes almost five minutes. The recorded times are new, and the tests that only a Mac
can run now count with the time they take there. That long test, which turns a team's job on and off, now runs only
for a change to a file it uses. The nightly and release runs always have it.
