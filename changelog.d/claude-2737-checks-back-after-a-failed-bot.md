### Changed — an update that leaves something down says so in words (#2737)

When a managed update finished but a bot, a service or a timed job could not be brought back, `host update status` led with `phase: done` and showed the rest as a list of unit names. Now every report opens with the same sentences: `status` and its `--json`, `--progress`, `--watch`, the updater's last line, the alert and the Plane event. They name everything that is down, with its team, the reason and the command that goes on: `ada (team acme) could not start: it did not report ready after its start.`

- **The reason comes from a fixed set of wordings,** made from how far the record shows the restore got. The error's own text can hold a path or a setting's value, so the alert and the event no longer quote it. `status --full` and `update.health_errors` keep it as before.
- **A team's lead is told the truth.** The notice after the restart said "Your team is back" even when one of its bots wasn't. It now names that bot.

### Fixed — one bot that cannot start no longer keeps every timed job off (#2737)

After an update, no timed job started while one service was not back. One bot that could not start left every team without its watchdog, checks and alerts, until someone ran `claudlobby host update continue`. The timed jobs now start once the restore has tried every service, whether each came back or not. A pass that is cut off before it came to a service still starts none.

- **The watchdog and the fleet pulse leave alone a bot whose service is not back:** its unit is missing, masked or not loaded, and nothing they do could help. A bot whose service is back is watched as always, whether its start worked or not.
- **An unfinished update is reminded of once a day,** with the alert's own sentences, to the people whom the alert went to. The first reminder comes a day after the last run ended. All teams' pulses share one mark, so there is one reminder a day, and one that did not go out is tried again.
- **A daily job that ran before `continue` counts** when `host update status` says which jobs have run since the update.
