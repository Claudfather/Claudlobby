### Added — replace a team's key with one command, tested before it is saved (#3401)

`claudlobby --fleet FLEET connector keys set NAME` asks for the new value at your terminal, without
showing it, and tests it with its provider. It then says which bots use the key and what the provider
answered, and saves the key for the whole team when you type `yes`. A key that fails the test can still
be saved.

After that it looks at the key each running bot really has, offers to restart those without the new one,
and restarts only those you name. It says first that a restart stops what a bot is doing, and that the bot goes on in
the same conversation. It ends with what each bot runs with. It says that you can delete the old
key at its provider only when no bot that uses it still has it, under a name it uses, and no file they start
from has it. Otherwise it says to keep the old key, and names each bot that is a reason to, and each file with the
number of the line. A bot that has the old key and does not use it is named too, but keeps nothing back. Run the command again with the same
value to see what each bot runs with once more: it then saves nothing.

A bot's tools count now: a key that a tool lists under `env:` in its `tool.yaml` is one the bot needs, so
`host doctor`, `host credentials reconcile` and the hourly key check say when it is missing, and it can be
replaced this way too. When a `tool.yaml` cannot be read, all three name the tool and still check every other
key, and this command refuses, since it cannot tell which bots use the key.

These also count what `env:` and `secret_files:` in fleet.yaml give a bot. A key that a bot gets there is no longer
called missing, and the advice for it is to change it there. The path that `secret_files:` gives for a key is not
sent to a provider as the key. The reconcile says that a key is absent only when a bot that needs it gets it
nowhere: not from fleet.yaml, its own `.env` or its Telegram channel either. Doctor and the hourly check say when
an empty value of a bot's own hides one.

The message about a key that stopped working now names this command.

A key check that was already under way when a key was replaced no longer reports the old key's answer.

Never put the value itself on the command line: it is refused there. The Plane records that the key
changed, and never any part of its value.
