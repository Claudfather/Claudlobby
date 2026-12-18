### Fixed — Keep failed-unit alerts open when a sweep cannot verify status (#3451)

`host supervision failed` now refuses malformed manager headers, misplaced launchd headers and unknown systemd states for owned units. Fleet pulse keeps its existing alert records through a refused read. A job's exit code alone cannot establish that maintenance caused a failure.
