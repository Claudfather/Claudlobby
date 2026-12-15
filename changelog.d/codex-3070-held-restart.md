### Added — Check that a held input alert ends with its pane (#3070, #997)

An offline worker presents the same synthetic draft after a restart. The canary checks that the old hold stays quiet until the watchdog sees a new hold with its own start time.
