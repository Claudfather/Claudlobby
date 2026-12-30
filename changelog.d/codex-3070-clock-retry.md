### Added — Canary checks for failed alert delivery after clock changes (#2120, #3070)

The offline canary checks that a manager can receive alerts again after a
clock rollback. It also verifies that a replacement manager gets both alerts
even when its tmux session has the same number as its predecessor.
The serial Linux harness now has the same 50-minute allowance as macOS.
