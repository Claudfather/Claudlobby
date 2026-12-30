### Changed — `fleet-status` reads the last 24 hours with `--since 24h`

The context check of the `fleet-status` skill runs `claudlobby --json fleet reports list --since 24h` as written; the bot no longer works out a cutoff time and pastes it.
