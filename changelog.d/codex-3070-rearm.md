### Added — canary check for a second worker outage (#3070, #831)

After the watchdog restores a worker, the canary checks that a healthy pulse lets the same manager receive a fresh alert if that worker goes down again.
