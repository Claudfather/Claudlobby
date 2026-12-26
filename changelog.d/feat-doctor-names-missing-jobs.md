### Added — `host doctor` names a team's timed jobs that should run and do not (#1003, #839)

`claudlobby host doctor` has a new `jobs` check. It counts the team's scheduled timed jobs and names those that the settings turn off. It warns about a job that is not installed, switched off or masked on this computer, whose installed file differs from the generated one, or whose last run failed, each with what to do. While an update is open, the jobs that it pauses are one passing line.
