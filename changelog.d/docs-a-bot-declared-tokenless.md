### Fixed — the documents say what a bot declared to have no Telegram token does at start

It counts as ready at once and raises no alert. The rows on `rc_timeout` and `RC_READY_TIMEOUT_S` read as if every bot
without a token raised one.
