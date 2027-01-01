### Changed — A team's bots are told the names that people gave them

A bot's instructions now have the names from `display_name`: its own, the team's and the other bots'. It uses them
when it writes to a person; commands, files, messages between bots and GitHub keep the short names. A team without such names has the same
instructions as before. When a bot is added from the workspace, the other bots are told its name too, and nothing else in their
instructions changes.

### Changed — The first words to a new team's lead hold when its names or its mission change

A team made from a person's choices starts with a greeting for its lead. It no longer repeats the names, and no
longer says that the team has no mission: it says that both are in the lead's instructions. They can change later,
and those first words stay.
