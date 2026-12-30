### Changed — A settings review says how to have a connector's copy first

`claudlobby config apply` names a new connector whose copy isn't on the computer yet, because the bot can be without it the first time that it starts. It now also says how to have the copy first: answer no, run `claudlobby --fleet FLEET host cache warm`, then `claudlobby config apply` again. The team's name is filled in. That second review can compare the connector, so one yes is enough. `config apply` itself still downloads nothing.

### Docs — What the page for the website says about a bot that leaves a team

`nobody_checks` and `nobody_changes` on that card are true only when the bot was the last one that did it. And the team's lead learns of the open tasks of the bot that left when it next looks at its brief, not at every start: after most starts it goes on with its earlier conversation.
