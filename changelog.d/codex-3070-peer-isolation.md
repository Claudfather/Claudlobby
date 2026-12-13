### Added — canary server isolation (#3070, #414)

Operators can compare private socket and pane identities on a disposable canary and stop just the worker server. The scenario checks that the manager survives and that the watchdog restores the worker once. The pulse scenario also verifies that only the idle manager stops raising `pane_stuck` after a sweep (#415). Linux canaries now expose their private registration links before the first pulse.
