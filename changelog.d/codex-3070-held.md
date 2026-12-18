### Added — held input and stalled turn canaries (#3070, #2070, #934)

Two offline worker states exercise idle reload, watchdog heartbeats and pulse alerts. The checks verify the manager's received instructions and that the worker's input stays untouched.
