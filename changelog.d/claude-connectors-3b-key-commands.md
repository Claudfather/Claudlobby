### Added — replace a team's key with one command, tested before it is saved (#3401)

`claudlobby --fleet FLEET connector keys set NAME` asks for the new value at your terminal, without
showing it, and tests it with its provider. It then says which bots use the key and what the provider
answered, and saves the key for the whole team when you type `yes`. A key that fails the test can still
be saved.

After that it offers to restart the bots that use the key, and restarts only those you name. It ends
with which bots run with the new key and which may still have the old one, so you know when the old key can
be deleted at its provider. Run it again with the same value to see that once more: it then saves nothing.
The message about a key that stopped working now names this command.

A key check that was already under way when a key was replaced no longer reports the old key's answer.

Never put the value itself on the command line: it is refused there. The Plane records that the key
changed, and never any part of its value.
