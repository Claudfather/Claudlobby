### Fixed — a team's stop also ends a start that was begun where Ctrl-C is ignored

The `run_team` stop of a whole team, which no page sends yet, first ends a start of that team that is still under way,
as Ctrl-C ends the command in a terminal. When the run that began the start was itself begun in the background of a
script, both ignored Ctrl-C: the start went on, and the stop answered `team_stopping`. Now the start hears it and ends
like any other. A `fleet start` that somebody types or puts in a script stays as it is.
