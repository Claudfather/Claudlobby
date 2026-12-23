### Added — see where a team's keys come from, and test the saved ones (#3401)

`claudlobby --fleet FLEET connector keys list` shows each key the team's bots use: what it is for, which file gives
the value, what its last test answered and when, and which bots use it. It looks at what each running bot really has.
A bot that runs with another value, or without the key, is named with the command that restarts it, and one that could
not be seen is said to be not known. A key that nothing sets comes with the command that sets it. The GitHub and Claude
sign-ins come last, with how to sign in again. `--bot BOT` shows one bot's keys, and `--json` has the same facts.

In your own terminal you see the last four characters of a key, and "set" for a short one. A pipe, `--json` and a bot
never get any part of it. The command asks no provider and changes nothing.

`claudlobby --fleet FLEET connector keys test` tests the saved keys now, as `host credentials check` does. With a key's
name it tests that one, and each key whose test uses its value. It records the answers, so a problem that is over ends,
and it exits with 4 when a key fails.
