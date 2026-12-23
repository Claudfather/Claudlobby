### Fixed — a refused update says why

`host update apply` and `host update continue` said only which stage refused. They now print its reason, as `host update status` does. When a bot was taken out of its team's file by hand, the reason names the bot, the file and the way back: put it back and run `host update continue`, and use `bot stop` to leave it down.
