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

## Checking hand-written lines

`claudlobby config validate` checks the computer, installation, selected fleet and each bot in
that order. It reports every unsupported assignment by file and line number, omits its text,
and fails the check. `claudlobby host env tiers` lists the selected files, including missing
ones. An empty assignment at a more specific level still hides an earlier value.

The shared reader in `claudlobby/standalone/env_files.py` takes the saved form above. For
hand-written files it also takes these literal spellings.

- Use one assignment per line, with an optional `export`. The name can use lowercase letters
  too. Keep `=` against the name and value.
- A plain value can use letters, digits and `_./,:@%+=-`. Quote a value beginning with `=`
  or containing `:=`, which zsh may expand.
- Single quotes keep the text between them exactly. Double quotes permit literal text and
  backslash escapes for a double quote, dollar sign, backtick or backslash. Use single quotes
  around an exclamation mark. Adjacent parts join into one value, so `NAME='it'"'"'s'` reads
  as `it's`.
- Blank lines and comments beginning with `#` are ignored. Put a space before a trailing comment.
  Use UTF-8 with a newline between assignments. A carriage return becomes part of the value in
  a shell, so the check flags it.

The reader skips a line that runs a command, expands a variable, leaves a quote open or
otherwise falls outside these forms. It still reads the next line. For example,
`URL='https://example.org/?a=1&b=2'` takes the whole address. The bare `&` in an unquoted
address would run part of the line in the background in a shell.

## What happens at startup

The launcher and the bot session both read these files as data. A bad line does not
run a command or stop the session. The startup log names the file and line number.
For example, if the fleet file has a malformed first line and a valid setting on the
second, the bot gets that second setting even when the computer has a different value.

The next fleet pulse reports the number of skipped lines and the first affected
level and line for that bot. A failed delivery is visible in the pulse log and
the affected channel retries on the next pulse. A clean startup read clears the
incident. To find every affected line, run `claudlobby config validate` for the fleet.

Key checks also inspect older assignments that only a shell could resolve. They can
report uncertainty without trying a different key. After a save, the CLI still checks
the running session to see which settings actually reached the bot.

## Keys that are files

In a `.env` file, give the literal absolute path, for example `APP_KEY_PATH='/keys/app.pem'`.
Startup skips unquoted `~/`, `$HOME/` and `${HOME}/` shortcuts. Key checks report an unknown
result for those paths without opening the expanded file or testing a key from an earlier level.

Some services give a file instead of a value, such as a GitHub App's private key. `connector keys set
NAME --file PATH` saves a copy of it under the data root, 0600 in 0700 folders:

- `state/keys/<fleet>/<NAME>.<date>-<time>` for the fleet
- `state/keys/<fleet>/<bot>/<NAME>.<date>-<time>` for one bot

It saves the path in the line for `NAME`, in the same step as any other key. Each save has a path of its
own, and no older file is changed or deleted, so the path that a running bot has says which file it
started with. A line that names a file of your own keeps working. A bot with
[shared-config isolation](fleet-yaml-schema.md) on cannot read this folder with Claude's own tools.
