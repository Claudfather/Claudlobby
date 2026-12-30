### Added — a team can merge a checked change into its own project without asking, where you let it

Until now a team's lead asked the person before each merge into a project kept on the computer. That stays the way it
is until the person lets a team do more. Then the lead merges a change by itself, once another bot of the team has found
exactly that commit good. `claudlobby project merge PROJECT --checked` does it. The person is still asked when no other bot
could check the change, when it builds on something they declined or haven't answered, and when it touches the bots'
instructions or the usual files for putting a project online. It covers no deploying, spending or deleting. Each merge
leaves one line in the team's room, with the bot that made it and the ones that checked it.

It is off until it is allowed, for one team at a time: with `claudlobby host owner allow-checked-merges` and
`revoke-checked-merges`, or on a Linux computer through a card in the workspace, which no page of the website asks for yet.
The bots on a computer share one account, so this catches mistakes and not a bot that sets out to cheat.

### Changed — bots leave Claudlobby's own records to its commands

A bot's settings now refuse `claudlobby plane emit`, `plane-emit.sh`, and `claudlobby` run with another `BOT_ID` or through
`env`. The commands a bot is told to use write these records themselves.

### Changed — the bot that checks says whether the tests ran

The reviewer of a project team now runs the project's tests for every change and says in its report how they ended, or why
they didn't run. A doubt it reports after its verdict counts as a request for changes.
