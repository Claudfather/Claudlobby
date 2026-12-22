---
name: bootstrap
description: "Use when a user is creating a fleet, or resuming a fleet setup they left unfinished. Guided fleet creation. Resume-aware — checks filesystem state and picks up where the user left off."
argument-hint: "[<fleet-name>]"
---

# Bootstrap

Walk the user through preparing a fleet and handing it off for operator
approval. Identify the authored source, managed installation, separate data root
and any retained update before proceeding. Use the stable
`INSTALL/bin/claudlobby` path confirmed by the operator.

## State Assessment

Before starting, check what already exists. Assign each step a status:

| Step | Check | NOT_STARTED | PARTIAL | COMPLETE |
|------|-------|-------------|---------|----------|
| Managed installation | Operator's preparation result and stable CLI path | No installation | Preparation or native prerequisites unresolved | Stable CLI, data root, source revision and observed native directory confirmed |
| Fleet source | Authored manifest and `$DATA/local/<fleet>/fleet.yaml` | No source | Draft or differing source | Intended source is explicit |
| Credentials | Check provider sign-in and selected tool access. Check whether required private `.env` entries are present without printing values | Required access absent | Placeholders or verification pending | Required access verified |
| Update | `"$CLI" --root "$DATA" host update status --json` | No request | Retained request pending | Expected request and configuration recorded as committed |
| Runtime | `"$CLI" --root "$DATA" --fleet <fleet> fleet status` | No committed fleet | Native or session state unknown | Exact bots observed running |

**Placeholder detection:** a value is a placeholder if it contains `xxxx`, `AAAA`, `your_token_here`, `REPLACE`, `ghp_xxxxxxxxxxxxxxxxxxxx`, or `8888888:AAAAAAAAAAAAAAAAAAAA`. Report the first incomplete step and offer to resume from there.

If an argument is provided, use it as the fleet name. Otherwise ask.

## Step 1: Fleet Identity

Ask the user:

1. **Fleet name** — lowercase, hyphenated (e.g., `my-fleet`). Used as the directory name under `local/`.
2. **Service prefix** — reverse-domain format (e.g., `com.myname.fleet`). Used for systemd/launchd unit names.

Use separate absolute paths for the managed installation and data root. Keep
the initial authoring file private and outside the data root. Follow
`documentation/getting-started.md` in the Claudlobby source checkout for the managed
installation and first-fleet options. Use the packaged `fleet.yaml.seed` if the
operator chooses Telegram and complete its placeholders. Use
`fleet.yaml.example` as a field reference.

## Step 2: Define Bots

For each bot the user wants to create, collect:

1. **What should this bot do?** — Map to expertise areas. Show available options:
   ```bash
   ls library/expertise/ | sed 's/.md$//'
   ```
2. **Pick a personality** — Show available voices:
   ```bash
   ls library/voices/ | sed 's/.md$//'
   ```
   Offer to show a preview (`head -5 library/voices/<name>.md`). Optional.
3. **What repos should it work on?** — GitHub org + repo list for scope.
4. **Model** — Explain the trade-offs: Opus (most capable, highest cost), Sonnet (balanced), Haiku (fastest, cheapest). Default: Sonnet.
5. **Timezone** — Ask: "What timezone are you in? e.g., America/New_York, Europe/London, Asia/Tokyo". Used for human-friendly timestamps in bot output. Set as `env: { TZ: "<value>" }` in the bot's fleet.yaml stanza.

Edit the authoring manifest for the initial bots. After the fleet is active,
`bot create` can author another bot in `$DATA/local/<fleet-name>/fleet.yaml`.
Hand the source change to the operator for review and publication.

```bash
"$CLI" --root "$DATA" --fleet <name> bot create \
  --name <bot-name> \
  --expertise <areas> \
  --model <model> \
  --telegram-handle <handle> \
  --yes
```

Explain each concept as it comes up. First-time users won't know what guardrails or protocols are — give a one-sentence explanation and suggest sensible defaults.

## Step 3: Telegram Setup

For each bot that needs a Telegram presence:

1. Guide the user through @BotFather:
   - Send `/newbot` to @BotFather
   - Choose a display name
   - Choose a username ending in `bot`
   - Copy the token
   - Go to `/mybots` → select bot → Bot Settings → Group Privacy → Turn off
2. Have the operator enter the token in the private fleet `.env` file.
3. If the fleet doesn't have a Telegram group yet:
   - Create a group, add all bots to it
   - Add @RawDataBot to get the chat ID (starts with `-100`)
   - Remove @RawDataBot after
4. If the fleet doesn't have the human's user ID:
   - Send any message to @userinfobot

Create `$DATA/local/<fleet-name>/` before writing the private fleet-tier
credentials file. Write values to `.env` without printing them:

```bash
TELEGRAM_TOKEN_<BOT_UPPER>=<token>
```

Patch `fleet.yaml` with the group chat ID, human Telegram ID, and timezone (if collected). The timezone goes in each bot's `env:` block as `TZ: "<value>"`.

## Step 4: Prepare the first update and hand off to the operator

Have the operator prepare the managed installation from their local shell
using `documentation/getting-started.md` in the Claudlobby source checkout. Ask for the
stable CLI path, prepared revision, exact data root and observed native
installation directory. Keep the native domain on macOS with the setup
evidence. Existing sealed hosts need the reviewed conversion described in the
managed update lifecycle. Preserve their recorded state.

After the operator verifies credentials and scope, give them the first-fleet
preparation command to run from their shell outside the bot session.

```bash
"$CLI" --root "$DATA" --fleet <fleet-name> fleet setup \
  --config "$AUTHORING_FLEET_YAML" --install-directory "$NATIVE_DIRECTORY" \
  --plan-only --json
```

Review the retained request ID, target revision, configuration fingerprint,
candidate configuration and consumer scope with the operator. The operator
decides whether to approve agent startup and run `host update continue` from
their shell using the same CLI and data root. An existing differing manifest
requires an explicit replacement decision.

For a later change to `$DATA/local/<fleet-name>/fleet.yaml`, validate it before
handing the update to the operator:

```bash
"$CLI" --root "$DATA" --fleet <fleet-name> config validate
```

Then use the operator procedure in
`documentation/fleet-update-lifecycle.md`. The operator reviews the authored
changes and full commit before dispatching an update. When diagnosing an
interruption, read `host update status --full --json` with the explicit data
root. Use `config diff CONFIG_FINGERPRINT --json` to inspect the retained render.
Preserve the original request and any unknown effects for operator recovery.

If validation fails, read the error and help fix it. Common issues:
- Missing expertise file → suggest an existing one or explain how to create a custom one
- Missing env var → guide the user to add it to `.env`
- Invalid YAML → identify the syntax issue

## Step 5: Warm the cache and verify the selected fleet

```bash
"$CLI" --root "$DATA" --fleet <fleet-name> host cache warm
```

Check the retained update and observed bot state before claiming that the fleet
is running.

```bash
"$CLI" --root "$DATA" host update status --json
"$CLI" --root "$DATA" --fleet <fleet-name> fleet status
```

If a bot fails to start, use `bot status` with the explicit data root and fleet,
then inspect its exact native unit or log path under that data root. For a
configured Telegram channel, use `host credentials reconcile` to check declared
and stored credential wiring. Confirm actual channel delivery separately.

## Step 6: Verify + Next Steps

For a fleet with Telegram enabled, verify the bot connection in the intended group. Suggest:

- Have the operator send a test message if Telegram is enabled
- Run `host doctor` with the explicit data root and fleet to see host and fleet checks

Remind the user:

> Your `$DATA/local/<fleet>/` directory, including `.env`, is not committed to
> the source checkout. Back it up separately.

## Rules

- Never skip credential validation. A bad token wastes 10 minutes of debugging later.
- Don't rush. Explain concepts as they come up — the user is learning claudlobby.
- If a step fails, diagnose before retrying. Read the error output.
- Keep authoring files separate from the data root until `fleet setup` copies
  them. For later edits, change the selected fleet source and hand it off for
  operator review and publication through the managed updater.
