### Changed — Fleet switch checks (#3070)

The switch tests now inspect generated systemd and launchd settings, run a disabled task recheck, read the installed switch table and check the warning for alerts that reach only a pane. This replaces the matching shell scenario.
