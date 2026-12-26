### Changed — `fleet uptime` reads the restarts once for the whole team

For each bot `claudlobby fleet uptime` went through all system events of the team of the last 30 days, to pick out the
restarts of that one bot. Now it goes through them once and gives each bot its own. The answer stays the same.
