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

`set_key`, `set_keys` and `remove_key` in `claudlobby/dotenv.py` change only the lines that set that
name, or those names, and every other byte of the file stays. `set_keys` saves all of its names in one
step, or none. The first such line becomes the new one, in its place, and the
others go. A name that is not there yet goes on the last line.

A line that sets the name is one row: the name, `=`, and one value. It may have `export` before it,
spaces before it or around `=`, and a comment or a lone `;` at its end, which goes with it. Outside
quotes the value holds no space, `;`, `|`, backtick or `$(`, and does not begin with `(`. So
`KEY=<your-token>` and `KEY=https://example.com/?a=1&b=2` are such lines.

These are left as they are, with a message that names the line and says what to change:

- a row that sets another name too, such as `KEY=a&&OTHER=b`, `KEY=a; OTHER=b` or `KEY= OTHER=b`.
  The message gives the other name, so neither key is lost. Put each on a line of its own. In an
  address, a capital name after `&` counts as another name: put quotes around that address. A
  name set inside the value, as in `KEY=${OTHER:=b}`, is not noticed
- any other row that starts like `KEY=` or `export KEY=`: one that does something else too, one
  whose value goes on in the next row, and one that is part of another name's value or of a
  here-document
- a row that changes the name in another way: `export OTHER=b KEY=a`, `KEY+=x`, `unset KEY`,
  `read KEY`, `for KEY in`, `printf -v KEY`, `${KEY:=x}`, or a line inside an `if` or a function. A
  word that only looks so, as in `echo KEY=x`, counts too
- a row that holds the name in a statement of several rows. Shells do not all agree on where a
  statement such as `OTHER="${A:-it's}"` ends, so it may be one that goes on
- a new name, when the file's last statement is not finished: a quote or a bracket that is never
  closed, a backslash at its end, or a here-document

Any other line, however strange, never stops a save. The new content is checked once more before it
replaces the file: the only row that sets the name is the new one, or there is none after a removal.

The file is read, never run, so a few lines can still set the name again unnoticed: one that sources
another file, builds a name or a command (`eval "A=1; KEY=x"`), does arithmetic such as
`((KEY=1))`, or gives the name to a rarer command, such as `mapfile KEY` or `select KEY in`.

These are left as they are too:

- a `.env` that is a link: the message names the real file, so you can change that one
- a `.env` that is not a regular file, has a second name (a hard link), or is another account's
- a `.env` that changed while the key was being saved, in an editor for example
- a `.env` whose lock file cannot be opened, because it is a folder or a link for example

The new file is written beside the old one, 0600, synced, read back and only then renamed over it,
so the old key stays until the new one is in place. A caller can add a last check of its own
(`last_check`), which runs right before the rename and stops it by raising.

Writers take turns on a lock file, `.env.lock`, which stays beside the `.env` and holds the number
of the process at work. One that has to wait says so once, naming that process, and waits until the
lock is free. Ctrl-C ends the wait with nothing written. A caller can pass a function of its own
(`waiting`), which hears that line, is called again on each try, and ends the wait by raising.

Use these functions for any code that changes a `.env` file. `tests/test_env_writer.py` lists every
function that may write one. Claude's sign-in is saved through
`set_key` too, the first one and one that takes its place.

## Who reads it

Three readers take a line of this form alike: `parse_env_file` in
`claudlobby/_runtime_scripts/lib-common.sh`, `read` in `claudlobby/dotenv.py`, and the bot's own
shell, which sources the file. They also accept other lines that people write by hand, but not all
in the same way: `parse_env_file` skips any other line that holds `;`, `|`, a backtick or `$(`.
`parse_env_file` and `read` go row by row, so to them a row inside a longer value is a line of its
own. The bot's shell passes on what it reads with or without `export`.

A line you write by hand can also stop the bot's shell before it gets to a key below it. Before a key
is saved, `connector keys set` asks `bash -n` whether it does. That finds a quote, an `if` or a brace
with no end. It does not find a `return`, or what stops only zsh, the shell of a Mac, such as
`SHARE=~no-such-user`. So once the key is saved, the command does not go by the files: it looks at what each
running bot has.

## Keys that are files

Some services give a file instead of a value, such as a GitHub App's private key. `connector keys set
NAME --file PATH` saves a copy of it under the data root, 0600 in 0700 folders:

- `state/keys/<fleet>/<NAME>.<date>-<time>` for the fleet
- `state/keys/<fleet>/<bot>/<NAME>.<date>-<time>` for one bot

It saves the path in the line for `NAME`, in the same step as any other key. Each save has a path of its
own, and no older file is changed or deleted, so the path that a running bot has says which file it
started with. A line that names a file of your own keeps working. A bot with
[shared-config isolation](fleet-yaml-schema.md) on cannot read this folder with Claude's own tools.

`state/keys/.github/` is not a fleet's. It has [GitHub for this computer](key-commands.md#github-for-this-computer), and no `.env`
names a file of it.
