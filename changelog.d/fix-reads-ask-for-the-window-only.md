### Fixed — event and message reads apply their time window first

`event list --since`, `bot status`, `fleet status` and the brief's alerts read every event of the fleet on record and
kept those of their window afterwards. They now start at the window. `message list` worked out the exact time of every
message on record, and now does so only for messages near its window. The coverage line of `event list` and
`fleet uptime` counted every recorded row, although it prints no count beside a window. The answers stay the same.
