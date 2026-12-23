### Added — a second team can be added to a computer already in use

`fleet add --config FILE` shows what adding a team does: the team, its bots, and the bots already here, because every running bot on the computer finishes its step, stops and starts again. A bot that was asked to stop is marked: it comes back with the others, and then stops. `fleet add --config FILE --start REVIEW` starts exactly that plan. Until now only a computer with no team could gain one without setting it up again.

A refused team changes nothing. The command refuses a name, service prefix or folder that is taken, an unfinished update, a bot at its usage limit, and a plan that no longer holds. It also refuses while another team's edit, or any other setting, isn't live yet, and names the team that changed. Only the new team's names are registered; every other team keeps its own.

A computer whose first team came from the website still reads as set up after a team is added at the terminal.
