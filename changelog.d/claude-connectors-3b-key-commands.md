### Added — replace a team's key with one command, tested before it is saved (#3401)

`claudlobby --fleet FLEET connector keys set NAME` asks for the new value at your terminal, without
showing it, and tests it with its provider. It then says which bots use the key and what the provider
answered, and saves the key for the whole team when you type `yes`. A key that fails the test can still
be saved.

After that it offers to restart the bots that may still have the old key, and restarts only those you
name. A bot with a key of its own is one of them when it began before that key was set. It ends with which
bots run with the new key and which may still have the old one, and says that you can delete the old key at
its provider only when nothing it can see still needs it. Run it again with the same value to see that once
more: it then saves nothing.
The message about a key that stopped working now names this command.

A key check that was already under way when a key was replaced no longer reports the old key's answer.

Never put the value itself on the command line: it is refused there. The Plane records that the key
changed, and never any part of its value.
