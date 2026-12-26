### Changed — On Linux, the bots of a team that is started come up together

`fleet start`, which is also what **Start again** in the workspace runs, now asks systemd for the start of every bot
first, the lead last, and only then waits for them. Before, it waited until one bot was ready and then began the next.
One bot that does not come up holds up none of the others, and the answer names every bot that did not: `failed_bots`
lists them all, and `failed_bot` is still the first. `fleet stop` and `fleet restart` fill it too. The hint beside a
start that failed says that `fleet start` can be run again.

A stop pressed while a team comes up still wins, also for a bot whose unit waits for its turn to start, and on every
computer also when it was carried out before that bot's turn came. Such a stop can take longer, because it can meet every
bot on its way up. Once a bot's start was asked for, the bot counts as one that should run, so the usual alert tells when
it never comes up. Ending `fleet start` with Ctrl-C no longer keeps the rest of the team down: `fleet stop` does.

`bot start` and `fleet restart` are as before, and a Mac still starts one bot after the other.
