### Added — `host doctor` names a team's timed jobs that should run and do not (#1003, #839)

`claudlobby host doctor` has a new `jobs` check. It counts the team's scheduled timed jobs and names those that the settings turn off. It warns about a job that is not installed, switched off or masked on this computer, whose installed file differs from the generated one, or whose last run failed, each with what to do. While an update runs, the jobs that it pauses are one passing line. A new `update` line warns about an update that has not finished an hour after it began to stop the bots.
