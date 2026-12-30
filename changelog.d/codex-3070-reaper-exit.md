### Added — worker subreaper exit check (#3070, #2158)

The Linux canary verifies that the worker's tmux server belongs to its own unit and subreaper. After the private server stops, the original subreaper must exit before the watchdog recovers the worker.
