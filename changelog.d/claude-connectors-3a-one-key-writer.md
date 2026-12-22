### Added — one writer for the keys in `.env` files, and one form for the line (#3401)

A key is saved as `export NAME='VALUE'`, which `documentation/env-file-grammar.md` defines. `set_key` and `remove_key` in `claudlobby/dotenv.py` change only that key's lines and keep every other byte of the file. A row that sets the key and is not a plain line of its own, such as one inside another key's value or one that does something else too, is left alone and named by its number, and nothing in the file changes. Replacing a key is one step: when the write, the sync, the read-back, a caller's own last check or the rename fails, the old key is still there. A `.env` that is a link, that changed since it was read, or whose lock file cannot be opened, is refused, and the message for a link names the real file. A value with a single quote or a character that is not printable ASCII is refused, and so is a name the computer, the launch or a bot's own settings use, such as `PATH` or `CLAUDE_BIN`. The message names the rule and never the value.

Two writers at once take turns. One that has to wait says so once, with the number of the process it waits for, and Ctrl-C ends the wait with nothing written. The program that calls it can listen to the wait and end it too.

`bot create`, the empty lines that a render adds and the canary's fixture use it. A render also keeps a `.env` byte that is not UTF-8 as it is. Claude's sign-in adds its own line, in the same form. A test lists the functions that may write a `.env` file.

`set_key_file` saves a key that is a file under `state/keys/`, 0600 in 0700 folders. The fresh-box check knows the folder. Shared-config isolation denies bots the folder, and the names `.env.tmp-*` and `.env.lock` beside the root `.env`.

### Changed — a saved value may hold `;`, `|`, a backtick or `$(` (#3401)

The launch reads the value of a line of exactly the written form as text. `bot create` now writes a Telegram token with `export` and quotes, and replaces the token's old line in any form. Its token name must be capital letters, digits and underscores, and not start with an underscore. A render writes a missing key's empty line as `export NAME=''`.
