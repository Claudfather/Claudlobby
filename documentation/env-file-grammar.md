# The line a key is saved as in a `.env` file

A bot's keys live in `.env` files at four levels: the computer, the installation, the fleet and the
bot ([which one wins](environment-variables.md)). Claudlobby saves a key in one form:

```sh
export NAME='VALUE'
```

- **Name:** capital letters, digits and underscores, not starting with a digit
  (`[A-Z_][A-Z0-9_]*`).
- **Value:** printable ASCII without a single quote. The quotes make every character between them
  plain text, so `$`, `;`, `|`, a backtick, `"`, `\`, `#` and spaces need nothing more.
- **Nothing else on the line:** no spaces before it, none after it, no comment.

An empty value (`export NAME=''`) is an assignment too. It hides a value from a level above.

## What is refused

| You try to save | The answer |
|---|---|
| a value with a single quote | refused: create another key at the provider and save that one |
| a value with a line break, a tab or an accented letter | refused: copy it again, or create another key |
| a name outside the form above | refused, without repeating it, because it may be a value typed in the wrong place |
| a name the computer, the launch or a bot's own settings use, such as `PATH`, `CLAUDE_BIN` or `BOT_DIR`, or one that starts with `_` | refused: a line for it can stop a bot's launch, or change what it starts |

A refusal names the rule and never the value.

## How a key is saved

`set_key` and `remove_key` in `claudlobby/dotenv.py` change only the lines that set that name, and
every other byte of the file stays. A line sets the name with or without `export`, indented, or
with spaces around `=`. The first such line becomes the new one, in its place, and the others go. A
comment or a lone `;` at the end of a replaced line goes with it. A name that is not there yet goes
on the last line.

The file is read as a shell reads it, from the top, following quotes, brackets and backslashes. A
row inside another name's value is part of that value, so it stays, even when it looks like
`NAME=x`.

These are left as they are, with a message that names the line and says what to do:

- a line that sets the name and does something else too: `NAME=a; OTHER=b`, or a second word
- a line that changes the name in another way: `export OTHER=b NAME=a`, `NAME+=x`, `unset NAME`, or a
  line inside an `if` or a function
- a value that runs over several lines
- a new name, when the file's last line is not finished: a quote that is never closed, or a
  backslash at its end

Any other line, however strange, never stops a save. What a line runs is not followed: a file it
sources, or a name it builds, can still set the name again.

These are left as they are too:

- a `.env` that is a link: the message names the real file, so you can change that one
- a `.env` that is not a regular file, has a second name (a hard link), or is another account's
- a `.env` that changed while the key was being saved, in an editor for example

The new file is written beside the old one, 0600, synced, read back and only then renamed over it,
so the old key stays until the new one is in place. A caller can add a last check of its own
(`last_check`), which runs right before the rename and stops it by raising.

Writers take turns on a lock file, `.env.lock`, which stays beside the `.env` and holds the number
of the process at work. One that has to wait says so once, naming that process, and waits until the
lock is free. Ctrl-C ends the wait with nothing written. A caller can pass a function of its own
(`waiting`), which hears that line, is called again on each try, and ends the wait by raising.

Use these functions for any code that changes a `.env` file. `tests/test_env_writer.py` lists every
function that may write one. Claude's sign-in adds its own line, in the same form, to a file that
has none. It does not take a turn on `.env.lock` yet, so do not save another key in the same file
while a sign-in finishes.

## Who reads it

Three readers take a line of this form alike: `parse_env_file` in
`claudlobby/_runtime_scripts/lib-common.sh`, `read` in `claudlobby/dotenv.py`, and the bot's own
shell, which sources the file. They also accept other lines that people write by hand, but not all
in the same way: `parse_env_file` skips any other line that holds `;`, `|`, a backtick or `$(`, and
a line without `export` usually does not reach the bot. `parse_env_file` and `read` go row by row,
so to them a row inside a longer value is a line of its own.

## Keys that are files

Some services give a file instead of a value, such as a GitHub App's private key. `set_key_file`
saves it under the data root, 0600 in 0700 folders, replaced in one step:

- `state/keys/<fleet>/<NAME>` for the fleet
- `state/keys/<fleet>/<bot>/<NAME>` for one bot

A service whose own program finds its file through a variable also needs that variable saved, once,
with this path. A line that names a file of your own keeps working. A bot with
[shared-config isolation](fleet-yaml-schema.md) on cannot read this folder with Claude's own tools.
