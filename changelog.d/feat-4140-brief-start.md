### Added — `brief --start`, a brief of limited size for a session that has just started (#4140)

`claudlobby --json brief --start` makes the same reads, checks and refusals as the full brief and gives an
answer of limited size: whole counts, the 10 most urgent tasks, 10 workstreams, the ID of every blocked wait, and
beside each list that is cut, how many there are and the command that lists all of it. It names the command
for the questions that wait for a person and gives no number for them. `--boot` and `--usage-since` do not
go with it. The full brief and `brief --boot` are unchanged.
