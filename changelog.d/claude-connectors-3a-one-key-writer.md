### Added — one writer for the keys in `.env` files, and one form for the line (#3401)

A key is saved as `export NAME='VALUE'`, which `documentation/env-file-grammar.md` defines. `set_key` and `remove_key` in `claudlobby/dotenv.py` change only that key's lines and keep every other byte of the file. Replacing a key is one step: when the write, the sync, the read-back, a caller's own last check or the rename fails, the old key is still there. Two writers at once take turns. A `.env` that is a link, or that changed since it was read, is refused, and the message for a link names the real file. A value with a single quote or a character that is not printable ASCII is refused, and so is a name the computer or a bot's own settings use, such as `PATH`. The message names the rule and never the value.

`bot create`, the empty lines that a render adds and the canary's fixture use it. Claude's sign-in adds its own line, in the same form. A test lists the functions that may write a `.env` file.

`set_key_file` saves a key that is a file under `state/keys/`, 0600 in 0700 folders. The fresh-box check knows the folder, and shared-config isolation denies bots reading it. A bot with that isolation, Claude Code's command sandbox and a GitHub App runs `gh` and `git` outside the sandbox, so both can still sign in.

### Changed — a saved value may hold `;`, `|`, a backtick or `$(` (#3401)

The launch reads the value of a line of exactly the written form as text. `bot create` now writes a Telegram token with `export` and quotes, and replaces the token's old line in any form. Its token name must be capital letters, digits and underscores. A render writes a missing key's empty line as `export NAME=''`.
