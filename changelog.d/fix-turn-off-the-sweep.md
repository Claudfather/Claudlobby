### Fixed — the code audit sweep and a briefing can be turned off in the team's file

Set `enabled: false` under `sweep:` in a team's `fleet.yaml`, or take a slot out of a bot's `briefing:`, and the next `claudlobby host update apply` turns that timer off, also when somebody paused it by hand. Until now the update was refused. Update to this version first, then turn it off and update again: both in one update is still refused. The update says what it turns off before anything stops, and `claudlobby host update status` says how to have it back.
