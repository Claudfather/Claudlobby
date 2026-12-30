### Added — Canary tests for pane alerts and account limits across startup (#3070, #997)

After a stop and start, the offline tests check that an unreadable manager pane no longer generates alerts and that a new worker draft gets its own start time. The new `--worker-activity limited` fixture checks that an account limit survives the same transition until a watchdog sweep observes an idle prompt.
