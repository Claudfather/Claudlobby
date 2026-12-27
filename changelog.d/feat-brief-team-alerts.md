### Added — a manager's brief shows the alerts of its team and of the computer (#2109)

An alert is recorded for a bot, for its team or for the computer. `claudlobby brief` showed only the bot's own, so a manager's brief said nothing of a failed reload or a full disk.

A manager's brief now has three groups under ALERTS: its own, `TEAM` with one line for each problem, and `COMPUTER`. The computer's alerts can be about any team on it. So they stand there without their text: only the type, how often, and the first and the last time. In `--json` the groups are `alerts.team` and `alerts.computer`. A worker's brief stays as it was.

`claudlobby event list --host` lists the events recorded for the computer, with their text. It is for the operator's own shell and refuses a bot.
