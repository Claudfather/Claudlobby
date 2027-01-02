### Fixed — Keep held messages until restarting bots return (#2145)

When a message is waiting and a bot fails to restart, the updater keeps
the message until the team recovers. Continuing the update checks the
team again and preserves the original delivery order and counts. An
interruption cannot repeat a held send or its recovery notice. A timer
failure alone does not delay delivery. Updates with no messages waiting
still tell the lead which bots could not start.
