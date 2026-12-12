### Changed — bot list shows published sessions

Breaking change. Use `config bots` for authored or seed rosters. `bot list` now covers
the host by default. `--fleet F` narrows it and `--running` filters to ready sessions.
Incomplete inventories retain observed rows and exit 6.
