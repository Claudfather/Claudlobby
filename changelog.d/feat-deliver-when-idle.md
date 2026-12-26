### Added — an assignment's instructions can wait until their bot is free (#3578)

`assignment deliver ASSIGNMENT_ID --when-idle [MINUTES]` hands instructions over once. When the bot is free, they go in at once.
Otherwise the command returns with `delivery=held`, and the framework types them when the bot's turn is over, in one line with
the messages that wait for the same bot. The wait ends without typing when its time is up (120 minutes without a number), when
the assignment's deadline passes, when the assignment ends or goes to another bot, or when the bot is stopped on purpose. The
sender gets a message that says why. Newer instructions for the same assignment, with the option or without it, take the place
of those that wait, and the answer names them under `replaces`.

While they wait, `instructions_state` reads `waits` in every read that has the field, and `assignment show` says until when. The
owner's page does not count a refused try for them as a failed send. A compaction that the bot asked for goes first.

### Changed — `fleet inbox` lives without the lookup of the instructions (#3578)

When the inbox can't read how far the instructions of open work got, it leaves out only that field and names it under
`attention.degraded`, as `brief` does under `degraded`. Before, the whole inbox failed.

### Fixed — a bot that restarted before its instructions came no longer reads `orphaned` (#3578)

`brief` called a late assignment `orphaned` when its bot had started again since the assignment was made, also when the
instructions went in after that start. Such an assignment now reads `overdue`: the session that runs has its instructions.

### Fixed — a stray file no longer holds up the messages that wait for a bot (#3578)

A file without a message ID in the folder of waiting messages stopped every message behind it for the same bot. It is now left
where it is and stops nothing.
