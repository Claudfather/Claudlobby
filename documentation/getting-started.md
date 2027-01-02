# Getting started

Prepare one managed Git checkout and Python environment, then prepare the first fleet through the same updater used for later changes. Installation and host data must have separate, dedicated absolute paths. Existing hosts with activation or recovery history need a reviewed migration; do not erase that evidence to use fresh setup.

## Prerequisites

Use a local operator terminal outside a bot or managed-service context. Choose the OS user deliberately: bots inherit its files, credentials and permissions. Read the [safety model](../README.md#safety-model).

Provision Git, CPython 3.10 or newer with working `venv` and `ssl`, `tmux`, `jq`, Claude Code, and a working native **user** manager (launchd on macOS or systemd user services on Linux). On Debian, creating a venv may require the administrator-provided `python3-venv` package. Unattended Linux operation also needs administrator-configured user lingering. Setup installs none of those prerequisites and never invokes `sudo`. If setup stops, or macOS asks a question, see [Help with setup](runbooks/setup-troubleshooting.md).

Some connectors run on this computer and need one more program: most of those need Node.js (`npx`), a few need uv (`uvx`). The `revenue-web-app` template has one, `github`, which needs Node.js. Without the program setup goes on and says `npm not found` or `uv not found`, but the bots don't get that connector's tools. [Where to get both](runbooks/setup-troubleshooting.md#programs).

### Prove the Python executable once

Set `PYTHON` to an explicit executable outside the future installation and data directories. Keep the resolved path printed by this check. A version string or `import venv` alone does not prove that a usable environment can be created.

```bash
PYTHON="/absolute/path/to/python3"
PYTHON=$("$PYTHON" -I -c 'import sys; from pathlib import Path; assert sys.version_info >= (3, 10); print(Path(sys.executable).resolve(strict=True))') &&
PROBE=$(mktemp -d) &&
"$PYTHON" -I -m venv "$PROBE/venv" &&
"$PROBE/venv/bin/python" -I -c 'import encodings, plistlib, ssl, sys; assert sys.prefix != sys.base_prefix; print(sys.version)'
```

Stop if any check fails. Remove only your own probe directory afterward.

## 1. Prepare the managed installation

Obtain a trusted source checkout or source export containing the Python package. It is needed to run the stdlib bootstrap module, not as the eventual runtime. Supply the trusted remote and ref explicitly; setup does not discover a latest version or an ambient repository. The ref resolves once to a full commit and retries retain that commit.

Claudlobby's own repository is `https://github.com/Claudfather/Claudlobby.git`, and a clone of it is such a checkout. The ref decides which version you get and how later ones come:

- **The newest version that passed every test** is what the commands below take. Its full commit is in the file [`version` on the branch `tested`](https://github.com/Claudfather/Claudlobby/blob/tested/version). Later, [`update`](fleet-update-lifecycle.md#a-fixed-commit) goes on to each newer version that has passed them too.
- **`main`** is the newest version. It may still wait for some of its tests. `update` works the same from there.
- **A release tag**, such as `0.1.4`, is exactly that version, but `update` never goes on from there: you name each later version yourself.

Set the folders to your own absolute paths. `REMOTE` and `REF` name the tested version of Claudlobby's own repository; change them if you trust another source or want another version. `git checkout` puts the clone on that version too, so use one without work of your own in it, and run `git fetch origin` in it first if it isn't new. Keep the commit that is printed: a retry needs the same one, and the file can name a newer one by then. If none is printed, stop there. `INSTALL` and `DATA` must not overlap each other or the independent host interpreter. The bootstrap command runs from `TRUSTED_SOURCE`; do not add `-I` to that module invocation because isolation hides the source module.

```bash
TRUSTED_SOURCE="/absolute/trusted/claudlobby-source"
INSTALL="/absolute/new/claudlobby-installation"
DATA="/absolute/new/claudlobby-data"
REMOTE="https://github.com/Claudfather/Claudlobby.git"
REF=$(git -C "$TRUSTED_SOURCE" show origin/tested:version)
git -C "$TRUSTED_SOURCE" checkout --quiet --detach "$REF" && echo "$REF"
(cd "$TRUSTED_SOURCE" && "$PYTHON" -B -m claudlobby.bootstrap \
  --installation "$INSTALL" --root "$DATA" \
  --remote "$REMOTE" --ref "$REF" --interpreter "$PYTHON" --json)
```

Preparation can download hash-locked runtime dependencies. It creates `INSTALL/src`, the final `INSTALL/env`, and stable `INSTALL/bin/claudlobby` and `INSTALL/bin/claudlobby-update` entries. It installs no editable package, creates no fleet recorder or owner grants, and starts no agents. Retain the returned source revision. On interruption, inspect retained files and retry the same inputs; do not reset or clean unrelated files.

Use the stable CLI for the native prerequisite check and the same installation preparation:

```bash
CLI="$INSTALL/bin/claudlobby"
"$CLI" --root "$DATA" host setup --installation "$INSTALL" \
  --remote "$REMOTE" --ref "$REF" --interpreter "$PYTHON" --json
```

This is the same preparation helper, plus the public host prerequisite/native catalog check. The native installation directory is `$HOME/.config/systemd/user` on Linux and `$HOME/Library/LaunchAgents` on macOS. Check that the observed `install_directories` name it; do not guess a replacement if the manager is unavailable. The first folder in systemd's list is another one, `user.control`. Keepalive never looks there, and `fleet setup` refuses it. Preparing the first fleet makes the installation directory when it is missing.

On macOS, also retain the observed native domain. A logged-in desktop terminal and an SSH/background session can select different domains (`gui/UID` and `user/UID`). Prepare new updates from the original domain. Continuing an interrupted update keeps its recorded domain, including when continuing a GUI-bound operation from a background session; it never moves the services implicitly. Preparation does not prove the agents will be available after a reboot: verify that separately in the intended login/session arrangement.

**Credential gate:** stop here until provider sign-in and the intended project/tool access are independently verified for this OS user. Signing in with `claude auth login` is not enough on its own: afterwards, open `claude` once in a terminal, keep the text style it offers, and press Enter past the security notes. If it then asks whether to trust the folder, you can choose `No, exit`. No bot gets ready until a person has done this once, because a bot can't answer those first screens. Preparation is not authentication or proof of agent readiness. Keep secrets in the appropriate private `.env` tiers, never in Git or command arguments. A key that the team needs from its first start goes into the team's own file before you continue in step 3: `$DATA/local/<fleet>/.env`, here `$DATA/local/example/.env`, with a line `export NAME='VALUE'` for each. Create the folder if needed, and `chmod 600` the file, so it is for your user only. Once the team is set up, [a command](#keys) writes the lines for you. Teams without channels need no Telegram credentials. The optional `fleet.yaml.seed` is for an operator who explicitly chooses Telegram; complete its placeholders and channel prerequisites before using it.

## 2. Prepare the first fleet

Provide an authored `fleet.yaml` whose `fleet.name` matches `--fleet`. See the [schema](fleet-yaml-schema.md). Set `NATIVE_DIRECTORY` to the native installation directory from step 1 and `CONFIG` to your reviewed authored file. To add more bots to that file with `bot create` before the fleet starts, put it at `$DATA/local/<fleet>/fleet.yaml`, here `$DATA/local/example/fleet.yaml`: that is where the command looks for it.

```bash
NATIVE_DIRECTORY="$HOME/.config/systemd/user"  # macOS: "$HOME/Library/LaunchAgents"
CONFIG="/absolute/private/fleet.yaml"
"$CLI" --root "$DATA" --fleet example fleet setup --config "$CONFIG" \
  --install-directory "$NATIVE_DIRECTORY" --plan-only --json
```

Alternatively, the [first-team template](first-team-setup.md) creates a lead, engineer and reviewer for an explicitly approved repository or local project and scope. The local-project option needs no GitHub/PAT; it still requires provider/native approval. Choose one fleet setup command, not both.

`--plan-only` prepares the real update record, candidate configuration and dependencies. It requires the native directory and starts no native updater or agents. Review the returned request ID, target revision, configuration fingerprint, candidate configuration and consumer scope. This is a retained operation, not a disposable preview. Do not rerun fleet setup to replace it.

The printed plan is long, about 340 KB for a team of three. This shows the request ID, target revision, configuration fingerprint and each service and job:

```bash
"$CLI" --root "$DATA" host update status --full --json |
  jq '.update | {request_id, target, config_fingerprint, services: (.scope | keys)}'
```

The candidate configuration is the team's file, `$DATA/local/<fleet>/fleet.yaml`, here `$DATA/local/example/fleet.yaml`.

The terminal also lists what the check of the configuration warned about, with missing credentials first. For example, `[env-unset] example/lead: TELEGRAM_BOT_TOKEN_LEAD: a required var resolves to no value at any .env tier` means that the bot `lead` can't reach Telegram yet. No warning stops the setup. Save a missing token in the team's `.env` file, as step 1 says, before you continue: a bot reads that file when it starts, so nothing has to be prepared again.

**Agent-start gate:** stop before the next command until you approve the reviewed scope and possible provider usage. A prepared result is not an active or healthy fleet.

## 3. Continue the original operation

```bash
"$CLI" --root "$DATA" host update status --json
"$CLI" --root "$DATA" host update continue
```

Continue uses the original request. At a terminal it stays until the end and says how it went. Once it says that a job of its own does the work, Ctrl-C ends only the watching. It may enroll native services, initialize the fleet recorder, publish the committed configuration and start approved consumers. After a timeout or lost response, inspect status and continue that same operation; unknown effects are not permission to create another request or resend work.

Check `host doctor`, `fleet status`, and meaningful bot/provider behavior separately. A committed configuration or successful dispatch does not prove startup health. Later changes to your settings use `config apply`. A later version of Claudlobby uses `host update apply`, with a full commit after it when you choose the version yourself; preserve pending operations before requesting another target. Existing-host migration and browser first-team cold-start acceptance remain separate work, not outcomes established by this walkthrough.

### Keys

Keep key and credential files out of a Claudron vault: `host doctor` names one that is committed in the vault's repository, that is staged there or announced with `git add -N`, or that git does not ignore there; `.env.test`, `.env.defaults`, `.env.dist` and `.env.schema` count as files that only show what belongs in an `.env`.

Once the configuration is committed, see which keys the team's bots need and which of them have no value:

```bash
"$CLI" --root "$DATA" --fleet example connector keys list
```

A key without a value says `Not set`, with the command that sets it. Type `"$CLI"` where that says `claudlobby`. That command asks for the value at your own terminal, and tests it with the provider where there is a test for it. It saves the key when you answer `yes`, and offers to restart the bots that need it. To put a new key in the place of an old one, follow [Replace a key](runbooks/replace-a-key.md).

## 4. Write to your lead

Your lead is the bot that `fleet.yaml` names as `manager`; `lead` below stands for its name. Look at the team first:

```bash
"$CLI" --root "$DATA" --fleet example fleet status
```

Each bot has a line, and the last line counts how many are up. Your lead is up when its own line shows `up` under `SVC` and no `down` under `TMUX`. Once it is, send it a first message that only asks a question:

```bash
"$CLI" --root "$DATA" --fleet example message send --to lead \
  --text "Tell me what you can do, and which bots you lead. Send your answer as a message reply."
```

Type `yes` when it asks you to confirm. It then prints the message's ID, which begins with `msg_`, and `delivery=received`. If instead it ends with an error and a line that begins `Inspect`, don't send the message again: the command on that line shows what became of it.

When that command shows `transport=failed`, the message was not sent, and a new send to your lead is refused while the old one is still pending. Once your lead is up, list the pending sends, then give that one up, with the long reference at the end of its line in place of `REF`:

```bash
"$CLI" --root "$DATA" request pending
"$CLI" --root "$DATA" request pending --dismiss REF
```

Type `yes` when it asks, then send your message again. [Send a message and recover it](key-commands.md#send-a-message-and-recover-it) says more about pending sends.

Wait for the answer, with your message's ID in place of `msg_...`:

```bash
"$CLI" --root "$DATA" --fleet example message wait msg_... --for reply --timeout 60
```

One wait lasts at most 60 seconds. `direct reply not observed` means that no reply has come yet: run the command again. If `fleet status` shows your lead idle and there is still no reply, write to it again and ask it to reply to your message.

Once a reply has come, the command prints it. The first line has two IDs, your message's and the reply's. The second says who wrote the reply and to whom, and ends in `captured` when the text is complete. The text follows.

A message is not a task. To see your team's open tasks:

```bash
"$CLI" --root "$DATA" --fleet example task list
```

With none open, it prints `No open tasks in fleet example.` With `--state all`, the list has the finished tasks too.

## Before you are away

`"$CLI" --root "$DATA" --fleet example fleet stop` stops your team: each bot finishes its step, your lead last, and `fleet start` brings them back. The scheduled jobs go on running and can still send alerts.

No task ends by itself, but a bot's assignment does: once its deadline is more than 7 days past and nothing was recorded on it in those 7 days. With the default deadline that is about 8 days after the task was given out, and the task then waits to be given out again. To keep one longer, move its deadline past your return (`task list --json` names each `current_assignment_id`):

```bash
"$CLI" --root "$DATA" --fleet example assignment reschedule ASSIGNMENT_ID --expected-by 2027-01-20T09:00:00Z --reason "away" --request-id UUID
```

For `UUID`, take a new one each time: `"$PYTHON" -I -c 'import uuid; print(uuid.uuid4())'` prints it.
