### Added — offline checks for briefing timer removal and dispatch records (#3070)

Tests now check that removing a fleet's last briefing slot deletes its systemd
and launchd files while preserving files for other prefixes. A public event
query over synthetic records distinguishes dispatches by fleet, bot, source
and slot and excludes deferred and older events.
