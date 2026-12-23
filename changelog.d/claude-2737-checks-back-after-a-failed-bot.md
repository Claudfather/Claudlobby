### Changed — an update that leaves something down says so in words (#2737)

When a managed update finished but a bot, a service or a timed job could not be brought back, `host update status` led with `phase: done` and showed the rest as a list of unit names. Now every report opens with the same sentences: `status` and its `--json`, `--progress`, `--watch`, the updater's last line, the alert and the Plane event. They name everything that is down, with its team, the reason and the command that goes on: `ada (team acme) could not start: it did not report ready after its start.`

- **The reason comes from a fixed set of wordings,** made from how far the record shows the restore got. The error's own text can hold a path or a setting's value, so the alert and the event no longer quote it. `status --full` and `update.health_errors` keep it as before.
- **A team's lead is told the truth.** The notice after the restart said "Your team is back" even when one of its bots wasn't. It now names that bot.
