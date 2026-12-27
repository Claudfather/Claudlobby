### Added — A bot can be taken off a stopped team, from the workspace

The computer half only: no page sends `take_off` yet. Until now a bot could be added to a team that somebody had made in the workspace, but not taken off it.

- One card, one yes. The card says what the team lacks without the bot, how many open tasks it has, what stays on the computer, and which approvals that nobody used are taken back.
- The team is stopped before and stays stopped. While the change runs, `claudlobby bot start` and `claudlobby fleet start` refuse for its bots, and so does the workspace.
- Nothing is deleted. The bot's folder and its own keys go to a place of their own on the computer, `state/left`. Its keys work at their services until you end them there.
- Its open tasks stay open. The lead's brief names them, so that it hands them out again.
- The bot that runs a team can't be taken off, nor the last one beside it. No page can bring a bot back yet.
- Every bot's settings get two rules, about the place where such a folder stays. They come with the update to this version, so all bots restart once, as for every update.
