### Changed — hints, guides and tests that need a bot down at once say `--now`

The hints that name `bot stop` as the way out of a refusal, the canary scenarios, two guides and
the tests that cover them now use `bot stop BOT --now` or `fleet stop --now`. Nothing changes for a person today: `--now` does the same as a plain stop.
They say it now because a plain stop will later let the bot finish its step first.
