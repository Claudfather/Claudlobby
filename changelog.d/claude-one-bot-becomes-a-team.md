### Added — A chief of staff and the website team can get another bot from the workspace

A chief of staff that works alone can get its first other bot from the workspace, and the website team a fourth one. With that bot the team gets the rules for sharing several jobs, as if the bot had been there from the start. Names, voices, models and missions stay as the person chose them. A chief of staff's team also gets its first project: a new, empty one on the computer, called as the person says or like the team.

The card adds what the bot that leads does from then on (`leads`), what each other bot may do more and what it may do no longer (`others`), and the project (`project`). From then on a chief of staff hands out the work, asks for an OK before a change goes into the project, and looks after open work from time to time. `overview` says `yes` in `takes_bot` for both teams.

A team's file with a comment in it, or with something of its own in a place that has to change, is left alone: the run refuses with `team_file_differs` and says which bot and which place. Any other bot alone still takes none, because it would have to stop doing its own work.
