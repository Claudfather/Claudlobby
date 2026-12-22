### Fixed — a bot whose Telegram token is in its channel folder counts as ready

The Telegram plugin also reads a token from the bot's channel folder, or as
`TELEGRAM_BOT_TOKEN` from a `.env`. Claudlobby's readiness check looked only for the
variable `token_env` names. Such a bot worked on Telegram, yet `bot start` waited its
whole limit and failed, and it was reported as "bridge down". The check now looks in
the same places as the plugin.
