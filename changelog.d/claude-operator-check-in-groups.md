### Changed — on a Mac, commands that check who is asking start much sooner

Before a command such as `claudlobby connector keys set`, `host update apply` or a team start, Claudlobby checks that a person asks and not a bot. On a Mac it asked launchd about every job on the computer, one program start each, and that took around 14 seconds in a trial. It now asks in groups. Who is let through stays the same, and an answer that is missing or can't be read is still a refusal.

If jobs keep starting or ending during the check, the refusal now names them and says to run the command again. If the computer's service manager doesn't answer in time, the command says so instead of ending in an internal error.
