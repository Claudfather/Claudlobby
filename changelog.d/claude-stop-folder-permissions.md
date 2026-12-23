### Fixed — a stop still works after the data folder was copied or restored

`bot stop`, with or without `--now`, was refused when a copy or a restore had changed the permissions of
`state/stop-requests`. Claudlobby now puts them right and the stop goes on.
