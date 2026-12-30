### Added — canary check for missing session alerts across manager restarts (#3070, #831)

The roster canary checks that repeated pulses deliver a missing session alert once to the manager and again to its replacement while the worker remains down.
The offline agent records hook warnings separately so they cannot be mistaken for unsent input during a restart.
