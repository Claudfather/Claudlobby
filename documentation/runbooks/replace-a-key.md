# Runbook — replace a key

For the person who looks after a team. It says what to do, in order, when:

- [you want another key, or the one you have ends soon](#replace-a-key);
- [a provider refuses a key, or a key is missing](#when-a-key-stops-working), or you have to end one at once;
- [a team or a bot no longer needs a key](#take-a-key-away);
- [the computer was set up again](#a-computer-that-was-set-up-again), also from a backup.

Use a terminal of your own on the computer where the team runs: the commands that change a key are refused to a bot. On a
Mac, take a Terminal window at the Mac itself. Over SSH or inside tmux the command may refuse, because it can't always
tell you from a bot there.

In the commands, `TEAM`, `BOT` and `NAME` stand for your team, one of its bots and the key's name, such as
`LINEAR_API_KEY`. `claudlobby` is the installation's own command, `INSTALL/bin/claudlobby` ([Getting
started](../getting-started.md)). What each command does in detail is in [A team's keys](../key-commands.md#a-teams-keys).

## Replace a key

Leave the old key valid at its provider until nothing has it any more. That is why deleting it comes last.

### 1. See where the key comes from

```bash
claudlobby --fleet TEAM connector keys list
```

```text
LINEAR_API_KEY, for linear
  From       the team: /path/to/data/local/crew/.env
  Value      ending in 0001
  Last test  works (2026-12-24 11:32 UTC)
  Used by    tester and writer
```

`From` says which place gives the value, and `Used by` which bots use it. Bots that get the key from different places have
a block each: replace the key in each of those places.

| `From` says | How you replace it |
| --- | --- |
| the team | With the steps below |
| BOT itself | With the steps below, and `--bot BOT` after the name |
| this computer, or this installation | [A key that every team reads](#a-key-that-every-team-reads) |
| fleet.yaml, a bot's Telegram channel, or a Claude settings file | [A key in another place](#a-key-in-another-place) |

When the name ends in `_PATH` and `From` is one of the first three rows, follow [A key that is a
file](#a-key-that-is-a-file).

Two things have steps of their own: Claude's and GitHub's sign-in, which `list` shows last with the command that signs in
again, and [a GitHub App's private key](github-app-setup.md#rotation-and-revocation).

### 2. Make the new key at the provider

Give it the same permissions as the old one, and leave the old one there. Some providers keep only one key at a time, so a
new one ends the old one at that moment. Telegram's BotFather does this with a bot's token. There, start step 3 first and
make the new key when the command asks for the value, so that the bots are without a working one only briefly.

### 3. Save it

```bash
claudlobby --fleet TEAM connector keys set NAME
```

The command asks for the value, tests it with the provider and shows what a yes would do. Nothing is changed until then.
Read the `Test` line first:

| `Test` says | What to do |
| --- | --- |
| works | Type `yes` |
| the provider refuses it | Press Enter, which changes nothing. Copy the key again, or make another one |
| valid, but it may not do what the bots need | Press Enter, add the permission at the provider, and run the command again |
| not tested: no bot reads it from here | Press Enter and go back to step 1: the bots get the key from another place |
| not tested: the file NAME names cannot be read | Press Enter, and check the path and the file |
| anything else that starts with `not known` or `not tested` | The provider may not have answered, or nothing tests this value. You can save it, but keep the old key until you have seen a bot use the new one |

Save keys that belong together, such as a client's ID and its secret, in one command: `connector keys set ID_NAME
SECRET_NAME`. For a single key, a password manager's command can give the value instead of you: pipe its output in and add
`--stdin`. If you sit at the computer itself, `--window` opens a page in its browser that takes the key instead of the terminal.
That page restarts the bots as well, so go on with step 5.

### 4. Restart the bots

A running bot keeps the key that it started with. The command names those bots and offers to restart them. A restart stops
what a bot is doing, and it then goes on in the same conversation. You can restart some of them now and the others later:
for each one that still has the old key, the last lines give its command, `claudlobby --fleet TEAM bot restart BOT`.

### 5. Read whether the old key can go

When there was a key before, the last lines are one of these two. For a value that is no key, such as an ID, neither
comes.

**`Keep the old NAME valid at its provider:`** and then the reasons. Work through all of them before you delete the old
key:

- A bot or a file still has the old key, or could not be looked at. That line, or the bot's own line above, says what to
  do. When a file gives a bot the old key, change that file first and restart the bot after it.
- The new key is not known to work. The `Test` line said why. When nothing can test the key, see a bot use the new one
  first.

Copy these lines before you close the terminal. If you run the command again with the same value, it may no longer know
the old key, and then it says nothing about it. That does not mean that the old key can go: look for it yourself then, in
the files and the running bots of every team, and in this computer's `gh` sign-in when it is a GitHub token.

**`The old NAME was not found.`** Below that is where the command looked and, under `It could not look at:`, what it could
not. Look in each of those places yourself. The command also can't know of programs outside this installation, or of other
computers. Only when none of all these has the key, delete it at its provider.

### 6. Check it

```bash
claudlobby --fleet TEAM connector keys test NAME
claudlobby --fleet TEAM connector keys list
```

`test` asks the provider again and says `works`, unless nothing tests this key. In `list`, the key's block has no
`Restart` line any more. Did something stop working after you deleted the old key? Then it was still using that one: give
it the new key too.

### A key that every team reads

A value from this computer or this installation is in a file that every team of the installation reads. Other programs may
read this computer's file too. `connector keys set` changes the file of one team or of one bot, not the shared one. A team
in the installation's own folder is the exception: its file is also the installation's, and the command then names the
bots of other teams that get the new key too.

- **For one team:** run `connector keys set NAME` for it as in step 3. The team then has a value of its own, which wins
  over the shared one. When nothing else needs the shared line, delete it from its file. The last lines name that file.
- **For all teams:**
  1. Make the new key, and change the line in the file that `From` names, in [the form a key is saved
     in](../env-file-grammar.md): `export NAME='VALUE'`.
  2. For each team, run `connector keys test NAME` and `connector keys list`, and restart the bots that `list` names.
  3. `list` names only the bots that use the key. Every other bot that has run since before the change has the old one
     too, so restart those as well.
  4. No command looks for the old key here. Delete it at its provider only when `test` says `works`, or you have seen a
     bot use the new one, and no other file, program or computer has the old one.

### A key that is a file

A name that ends in `_PATH` has the whole path of a file as its value, and the file has the key. Follow the steps above, and
in step 3 give the command the new file, as you got it from the provider:

```bash
claudlobby --fleet TEAM connector keys set NAME --file NEW_FILE
```

Add `--bot BOT` when `From` says BOT itself. On your `yes`, the command saves a copy of the file in the installation, for
your user only. The bots read that copy from their next start. What is different from a key that is a value:

- **A bot that was started before the save** counts as having the old key until it restarts, whatever is in the old file by
  then. The program that uses the key may have read it already. So don't put the new key into the old file yourself:
  nothing can tell then which of the two a running bot has.
- **`Not for the shell of BOT`** comes when a bot has both isolation and the sandbox on. Its connectors can read the copy,
  but what its shell starts, such as `git`, can't. If it has to, leave `--file` out and type the whole path of a file in
  another folder. That file is then the one that the bots read, so leave it there.
- **No file is deleted.** The last lines name the older files of this key that are still there, and say when the file that
  you gave still has the new key in it. Once step 5 lets the old key go, delete it at its provider, and then those files.
- **`whether this one is the same key cannot be told`** comes when `openssl` can't open one of the two files, as with a
  passphrase. Look for yourself: `openssl pkey -in FILE -pubout` prints the part of a private key that is no secret. If one of
  the files begins with `BEGIN OPENSSH PRIVATE KEY`, use `ssh-keygen -y -f FILE` on both instead, and compare only the long
  text after the first word, since a comment can stand behind it. It reads only a file that no other user can read: `chmod
  600 FILE`. When both files give the same, they have the same key: get a new one from the provider before you delete
  anything there.

When you run the command again with the same file, nothing is saved. It still knows the older copies that it made, but no
longer a file of your own that the bots had before that. So copy the last lines, as step 5 says.

### A key in another place

No command changes a key in fleet.yaml, in the folder of a Telegram channel or in a Claude settings file. Change it
yourself:

- **`env:` in fleet.yaml:** change the value there, then run `claudlobby host update apply`. That also takes the newest
  tested version of Claudlobby, and every running bot stops and starts again.
- **`secret_files:` in fleet.yaml:** put the new key in the file that it names, and restart the bots under `Used by`.
- **A bot's Telegram channel, or a Claude settings file:** change it in the file that `list` names, and restart the bots
  under `Used by`.

Nothing is tested before you save here, so run `connector keys test NAME` afterwards. It tests a value from `env:` and
from a Telegram channel. From `secret_files:` it tests only names that end in `_PATH`. It does not read Claude settings
files, and calls a key that is only there missing.

No command looks for the old key either. Delete it at its provider only when `test` says `works`, or you have seen a bot
use the new one, and nothing else has the old one.

## When a key stops working

An hourly check tests every key that it has a test for. The team's lead and its alert chat get a message when a provider
refuses a key, when a key can't do what the bots need, and when a key is missing. The message names the key, its bots and
what puts it right. The bots that use the key are told to pause the work that needs it. Everything else goes on.

1. **Only a permission is missing:** add it at the provider and run `connector keys test NAME`. You are done when it says
   `works`.
2. **The key is refused:** make a new one at the provider. **It is missing:** use the one you have, or make one.
3. **Save it where the message says,** or the key's block in `connector keys list`, and restart the bots, as in steps 3
   and 4 above. In the message, "the root .env" is this installation's file and "the host .env" this computer's:
   [every team reads those](#a-key-that-every-team-reads).
   When the new key works, the bots and the lead are told that the problem has ended, also when you didn't wait for the
   next hourly check.
4. **Change the places that still have the old key.** It is refused already, so there is nothing to keep valid. But what
   reads those places keeps failing until they have the new one.

**To end a key at once,** for example when somebody leaves, do it the other way round: delete the old key at its provider
first, then make and save a new one. Until the new one is saved and the bots are restarted, they can't do the work that
needs it.

## Take a key away

```bash
claudlobby --fleet TEAM connector keys remove NAME
claudlobby --fleet TEAM connector keys remove NAME --bot BOT
```

The first takes the team's key away, the second one that BOT alone has. From the other places of step 1 you take a key
away by hand:

- **This computer's or this installation's file:** that line gives the key to every team. Delete it only when no team and
  no other program needs it. To take the key from one team, put `export NAME=''` in that team's `.env`, which hides the
  shared one, and restart its bots. If that team lives in the installation's own folder, its `.env` is every team's: put
  the line in the `.env` of each of its bots instead.
- **fleet.yaml, a Telegram channel's folder or a Claude settings file:** delete the line there, as you would [change
  it](#a-key-in-another-place). A Claude settings file can serve other teams and your own Claude too, and `defaults:` in
  fleet.yaml serves the whole team: delete the line only when none of them needs the key.

Before the question, `remove` says what each bot needs the key for and what it gets instead. That can be the key of
another place, which it tests, or nothing, and then it says what stops working. It changes the file only on your `yes`,
offers the restarts, and ends as in [step 5](#5-read-whether-the-old-key-can-go). For a key that is a file it takes only the
path away, and says nothing of the file or its key: delete that key at its provider, and then the file, only when no bot, no
file and no other program uses it any more.

Do the bots get no other key, and still have the service in fleet.yaml? Then the hourly check reports the key as missing.
Take the service out there too, and run `claudlobby host update apply`. That also takes the newest tested version of
Claudlobby, and every running bot stops and starts again.

## A computer that was set up again

A backup made with `claudlobby host backup create` leaves out every `.env` file and every sign-in. A key that you wrote
into fleet.yaml, or keep in the team's `library` folder, is in it ([what a backup has](../backup-and-restore.md)). A
restored backup can't be started yet either, so the team is set up as a new one, and gets its keys again.

1. **Stop the old computer.** If it still runs, stop its team there and leave it stopped. The same team must never run on
   two computers.
2. **Set the team up** as in [Getting started](../getting-started.md). That has you sign Claude in before the team starts.
3. **See what is missing:** `claudlobby --fleet TEAM connector keys list`. A key without a value says `Not set`, with the
   command that sets it. The sign-ins of Claude and GitHub come last, each with the command that signs in.
4. **Put the files with keys back:** each one that a `_PATH` key or `secret_files:` names, and [a GitHub App's private
   key](github-app-setup.md#the-older-way-host-github-app-setup) that `host github-app setup` was given. Then restart the bots that use them. `list` does not
   say when such a file is gone, nor that this restart is needed.
5. **Enter each key again** with `connector keys set`. You can name several at once. For a GitHub App,
   `connector link github --existing` asks for its ID and its key file and gets the rest from GitHub. If you no longer have a value, make a
   new key at the provider. The command doesn't know the old one here and says nothing about it: delete it when nothing
   else uses it.
6. **Test them all:** `claudlobby --fleet TEAM connector keys test`. It exits with 4 while one fails or is missing. A 0
   does not say that all of them work, so read the lines too: some may have no answer or be `not checked`.

If you put `.env` files back from a copy of your own, only step 5 gets shorter. Do the others all the same: the copy may
have keys that were replaced since.
