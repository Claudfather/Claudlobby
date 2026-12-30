### Fixed — Four answers of the command line now say what happened and where to look

`claudlobby fleet notify` that could not be confirmed now also shows in its text how each of the two channels ended, and the request and event IDs. `task recheck` leads to the question that a task waits for: `fleet inbox`, then `task question show EVENT_ID`, with the root and the team that were given. `task question answer --file` with a file that is missing, empty, not UTF-8 or too long is an input error (exit 2) and no internal one.

A line that the command line can't read is answered with the help of the command that was typed, and in JSON where the command itself answers in JSON. In a JSON error, `command` now names that command or group, for example `message.open` where it was `message`.
