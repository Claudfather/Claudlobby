### Added — remove a team's key, and give one bot a key of its own (#3401)

`claudlobby --fleet FLEET connector keys remove NAME` takes a key away from the whole team. Before it asks, it says what
the bots need the key for, which file it goes from, and what each bot gets instead: the value of this installation or this
computer, which it tests first, or nothing, and then what stops working. Where it cannot tell what a bot gets, it says that
and why. It removes the key only when you type `yes` at your own terminal. Only the lines for that name go, from that one
file. Then it offers the restarts and says whether anything still has the old key, as `connector keys set` does. When there is
nothing to remove, it says so and changes nothing.

`--bot BOT` does the same for one bot's own value, and the bot gets the team's back. `connector keys set NAME --bot BOT`
saves a key for one bot alone, and says that it hides the team's for that bot.

The Plane records a removal too, and which bot a key was for, never any part of its value.

### Changed — `connector keys set` looks for the old key in more places (#3401)

After you replace a key, the command says whether anything still has the old one. It now looks at every running bot, also at one
that declares no use of the key, and offers to restart such a bot of your team too. It also looks in files that it finds named
in the bots' files, such as a private key's, in the folder of the bot that sends the alerts, and at this computer's GitHub
sign-in. For each place that has the old key it says where that is, and to keep the key valid at its provider. When it does not
find the key, it says where it looked, file by file for the named ones, and what it could not look at, and that you can delete
the key at its provider if nothing else uses it.
Before, it looked at the bots that use the key and the files they start from, and then said that you can delete it.

### Fixed — a very long line in a `.env` does not hold up `connector keys set` (#3401)

A line for the key with thousands of spaces in it could keep the command busy for minutes.

### Changed — a problem with a bot's own key names the command (#3401)

The message about a key that a bot has for itself now names `connector keys set NAME --bot BOT`, where it said to edit the
file. When a key is removed at one level, a bot whose next value for it fails too is no longer told to take up its work. One
whose next value got no answer, or cannot be tested, is told that it is not known to work.

### Changed — a bot that joins or leaves a key's open problem is told (#3401)

A bot that moves to a key that already has an open problem, or that is new and uses it, is now told to pause that work, once,
and the manager and the alert chat are told which bot it is. Before, only the bots of the first message were told. A bot that
gets another key that works, while the problem goes on for others, is told to take up its work, once.
