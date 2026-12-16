### Added — Canary coverage for reminders about parked workers (#2243, #3070)

The offline canary simulates one sweep before day three and two at the
reminder deadline. It checks that the manager receives just one reminder,
the Plane records the operator's stop and start, and all three sweeps
report the worker as intentionally stopped.
