### Added — A canary check for overlapping alerts after a manager restart (#831, #888, #3070)

The offline canary checks that a replacement manager receives both outstanding
alerts. If one fault clears and returns, only that alert should repeat.
The test crosses the default six-hour reminder window without changing the
host clock.
