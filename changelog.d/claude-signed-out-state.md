### Added — a bot whose Claude sign-in ended says so

When Claude refused a bot's sign-in, the bot read `idle` or `unknown` and nothing gave the cause. Claude Code names it at
the end of the failed turn (`authentication_failed`), and Claudlobby now keeps that until a turn succeeds.
`presence`, `overview`, `fleet status`, `bot status` and the directory read say `signed_out`, and `presence` and the
status commands say since when (`signed_out_since`).

The state ends when a turn succeeds, a tool runs, an account limit answers instead, or the bot is started after a new
sign-in was saved in a settings file it reads. A restart with the old sign-in changes nothing.
