### Added — save several keys in one go, or take one from a command or a file (#3401)

`claudlobby --fleet FLEET connector keys set` takes several names now, such as a client's ID and its secret. It asks for
each value, tests them together, says for each one what a yes does, and asks once. They are saved in one step: all of
them or none, and the end says for each name what came of it. A name that you give no value for stays as it is. Each bot
is offered one restart.

For one key, `--stdin` takes the value from a command that you pipe in, such as your password manager's, and `--file PATH`
from a file. One line break at its end is left out. A value with any other, or with a space at either end, is refused, and
nothing of it is shown. The questions are still asked at your terminal. After a save from a file, the command says that
the file still has the key.

A value that a key's test needs, and that the bots have nowhere, is asked for in the same go. For a PostHog key it takes
the project and the address from PostHog's own list, and lets you choose when there are several. It takes none that would
also reach a bot with another key, and none that a bot may have already, and says so.

### Changed — small differences of `connector keys set` with one name (#3401)

- A value that cannot be saved, such as one with a single quote, is asked for again. It ended the command before.
- Ctrl-C while you type the value ends the command with exit code 4, as it does elsewhere. The code was 0 before.
- In a team in the installation's own folder, a key that its file does not have yet now names the bots of other teams that
  will get it too, as it did for a key that the file has.
- When the line for the key changes while a question is open, nothing is saved, and the command says so.

### Changed — `connector keys set` and `remove` list what happened by key with `--json` (#3401)

`data.keys[]` has one entry per key, with the fields that were in `data` itself. `level`, `bot` and `file` stay in `data`.
