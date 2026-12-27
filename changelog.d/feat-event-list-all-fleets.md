### Added — `event list --all-fleets` lists every fleet's events (#1585)

`claudlobby event list --all-fleets` lists the events of every fleet on the computer, newest first, with the fleet in a column before the bot. It is for the operator's shell: a bot's session is refused. The filters, `--limit` and `--cursor` work as they do for one fleet, a fleet that has no folder here any more still shows its rows, and the computer's own events stay with `--host`. With `--json` each item names its fleet and `data.fleet` is null. The list of one fleet is unchanged.
