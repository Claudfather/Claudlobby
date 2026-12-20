### Fixed — Keep held messages until restarting bots return (#2145)

If a bot fails to restart during an update, the updater now keeps held
messages and waits to tell the lead the team is back. Continuing the same
update gives each message its one delivery attempt once the bots recover,
even if an unrelated timer still needs attention.
