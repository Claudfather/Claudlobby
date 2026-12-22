### Added — a team lead may use `--now` when it stops its bots

The lead's generated permissions now include `bot stop BOT --now`, with or without a reason, for every other bot on its
team, and `fleet stop --workers --now`. They cover the same bots as the plain stops it may already run, and `--now`
does the same as a plain stop today. The lines arrive with the next `fleet generate`. No other bot gets them.
