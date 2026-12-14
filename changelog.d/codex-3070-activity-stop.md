### Fixed — macOS canary teardown (#3070)

`canary down` retries a bot stop once if launchd activity changed during the inventory read before the stop began. It verifies the canary and unit definitions again first. An uncertain stop is never replayed.
