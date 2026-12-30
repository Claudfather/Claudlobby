### Added — Verify all four environment tiers across worker restarts (#1226, #3070)

The offline canary compares seven synthetic settings with the compositor
and checks that the worker and credential report both see a placeholder
provided only by the canary home. It records no credential values.
