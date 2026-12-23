### Added — a bot can be added to a team that is already running

`--fleet TEAM bot add --config FILE` shows what adding a bot does: every setting it gets, and the bots that restart, because every running bot on the computer finishes its step, stops and starts again. `bot add --config FILE --start REVIEW` starts exactly that plan. The team's file gains only the bot, and the lead can hand it work. A new bot reports to the team's lead.

A refused bot changes nothing. Besides what `fleet add` refuses, the command refuses a bot that would start without the permission check, whether by its own settings or its team's defaults, one allowed to run any command when its job doesn't allow that, one with hooks of its own, and one with a start option it doesn't know. When the job allows any command, the plan says so. It also refuses a name that an earlier bot of the team had, and a bot that would start with Telegram, which a new bot can't be signed in to yet.
