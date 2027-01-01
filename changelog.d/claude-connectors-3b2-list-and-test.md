### Added — see where a team's keys come from, and test the saved ones (#3401)

`claudlobby --fleet FLEET connector keys list` shows each key the team's bots use: what it is for, which file gives
the value, what its last test answered and when, and which bots use it. It looks at what each running bot really has.
A bot that runs with another value, or without the key, is named with the command that restarts it, and one that could
not be seen is said to be not known. A key that nothing sets comes with the command that sets it. The GitHub and Claude
sign-ins come last, with how to sign in again. `--bot BOT` shows one bot's keys. `--json` has the keys, their places, their
last tests, their bots and what is wrong with a value.

In your own terminal you see the last four characters of a key, and "set" for a short one. A pipe, `--json` and a bot
never get any part of it. The command asks no provider and changes nothing.

`claudlobby --fleet FLEET connector keys test` tests the saved keys now, as `host credentials check` does. With a key's
name it tests that one, and each key whose test uses its value. It records the answers, so a problem that is over ends.
It exits with 4 when a key fails or is missing, and with 0 for a value that nothing tests.

### Changed — a key problem says which steps a person takes (#3401)

The message about a key problem goes to bots too. It now says that a person runs `gh auth login`, and that a person applies
a change in fleet.yaml with `claudlobby host update apply`: a bot is refused both.

### Fixed — `host doctor` counts a key that was tested before the first whole key check (#3401)

`connector keys set` and `connector keys test NAME` test one key and record the answer. Until the first whole key check
had run, `host doctor` still said that no key answer is recorded. It now shows those answers, with the time of the
oldest one, and names what no test has covered yet. Its line says "1 without a check" for a key that nothing can test,
where it said "1 not checked", and "1 not in this record" for one that has no answer yet.

One recorded answer that cannot be read no longer hides the whole key check before it, and no longer keeps the key check
from using its record.
