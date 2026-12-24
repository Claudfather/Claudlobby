### Added — remove a team's key, and give one bot a key of its own (#3401)

`claudlobby --fleet FLEET connector keys remove NAME` takes a key away from the whole team. Before it asks, it says what
the bots need the key for, which file it goes from, and what each bot gets instead: the value of this installation or this
computer, which it tests first, or nothing, and then what stops working. Where it cannot tell what a bot gets, it says that
and why. It removes the key only when you type `yes` at your own terminal. Only the lines for that name go, from that one
file. Then it offers the restarts, as `connector keys set` does, and says that you can delete the old key at its provider
only when no bot that uses it still has it, in any team of this installation, no file they start from has it, and what they
have instead is known to work. Where it cannot tell one of these, it says what it could not tell, and to keep the old key. When there is nothing to remove, it says so and changes nothing.

`--bot BOT` does the same for one bot's own value, and the bot gets the team's back. `connector keys set NAME --bot BOT`
saves a key for one bot alone, and says that it hides the team's for that bot.

The Plane records a removal too, and which bot a key was for, never any part of its value.

### Changed — a problem with a bot's own key names the command (#3401)

The message about a key that a bot has for itself now names `connector keys set NAME --bot BOT`, where it said to edit the
file. When a key's problem ends at one level because the key was removed there, a bot whose next value for it fails too is
no longer told to take up its work.

### Changed — a bot that joins or leaves a key's open problem is told (#3401)

A bot that moves to a key that already has an open problem, or that is new and uses it, is now told to pause that work, once,
and the manager and the alert chat are told which bot it is. Before, only the bots of the first message were told. A bot that
gets another key that works, while the problem goes on for others, is told to take up its work, once.
