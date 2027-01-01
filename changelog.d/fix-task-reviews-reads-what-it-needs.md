### Fixed — `task reviews` reads what it needs, not the whole record

`claudlobby task reviews` read every report, every system event and every date on record on each call, so it took
longer with every day a host runs. It now reads the reports written since the oldest review or comment on the pull
requests it shows, and one row for the date on which the record starts. In its JSON answer `rows` and `fleets` speak
of those reports only. `event list` and `fleet uptime` also say plainly that the readers installed at a root are older
than the command, where they printed Python's words.
