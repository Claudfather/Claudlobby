### Fixed — a bot command that has to wait says for whom (#2228)

Only one command at a time may start, stop, restart, interrupt, compact or ask a bot for its handoff on a computer, on any
team. A second one was refused and could not learn which one it was. The refusal now names it: the operation, its team and
bot, since when, and the process. A bot that restarts itself gets the same words, where it was told that a "witness was not
admitted". `bot stop --now`, `fleet start` and `fleet restart` show them too, and say that the command may be tried again.
