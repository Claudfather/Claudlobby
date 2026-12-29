---
name: add-bot
description: "Use when the user wants to add a bot to a fleet. Conversational. Writes the bot's settings, then hands the operator the command that adds it."
argument-hint: "[--fleet <name>] [--name <bot-name>]"
---

# Add Bot

Guide the user through adding a new bot to their fleet. Collect requirements conversationally, write its settings, then hand the operator the command that adds it. Only the operator can add a bot.

## Procedure

### Step 1: Collect requirements

Ask the user (or parse from arguments if provided). Do not dump all questions at once -- gather them conversationally, one or two at a time.

- **Bot name** — lowercase, alphanumeric + hyphens. Suggest a name based on the described role if the user does not have one.
- **What should the bot do?** — Map to expertise areas from `library/expertise/`. List available options:
  ```bash
  claudlobby library list
  ```
  Read frontmatter descriptions to help the user choose.
- **What personality?** — Use the voices listed by `claudlobby library list`, which includes the selected package and fleet overlay. Voice is optional.
- **What model?** — sonnet for cost-efficiency, opus for complex tasks. Default: inherit from fleet defaults.
- **What repos should it work on?** — These become `scope.repos` in the bot's fleet.yaml stanza.
- **Does it need Telegram?** — A new bot in a running team starts without it; set it up once the bot runs (see Step 4).

Provide sensible defaults based on the described role. A code-review bot defaults to sonnet, software-engineering expertise, and the fleet's existing repos.

### Step 2: Write the bot

`claudlobby fleet list` names the teams that already run on this computer.

**The team runs already.** Write the bot in a file of its own, never in the team's `fleet.yaml`: an update refuses a bot that was written there. The file holds the bot's name and the settings it would have in fleet.yaml, without `reports_to` (it reports to the lead), `manages` or `hooks`:

```yaml
name: designer
expertise: [software-engineering]
mission: Draw each page before it is built.
channels: []
```

**The team has not started yet.** Run `claudlobby --fleet <name> bot create` with `--name`, `--expertise` and `--yes`. It writes the bot into the team's fleet.yaml and starts nothing.

### Step 3: Hand it to the operator

Show the user the settings, then give the operator this exact command to run from an operator shell outside the generated bot session.

For a team that runs already:

```bash
claudlobby --root <data-root> --fleet <name> bot add --config <file>
```

It only shows the plan: the bot's settings, and every bot on the computer that restarts. The operator starts that plan with the `--start REVIEW` it prints. When it refuses, it says why and changes nothing: fix the file and plan again.

For a team that has not started yet, `bot create` prints what comes next on this computer. Give the operator all it prints.

When no team has started on the computer, its commands prepare the first start and then start it:

```bash
claudlobby --root <data-root> --fleet <name> fleet setup --config <fleet.yaml> --install-directory <native-directory> --plan-only
claudlobby --root <data-root> host update continue
```

When the computer already runs, its commands take the team's file out of `local/` and plan the team from there. Everything else stays in the team's folder, and the plan names what the team will use of it:

```bash
mv <team-folder>/fleet.yaml <file>
claudlobby --root <data-root> fleet add --config <file>
```

An update takes in neither: before the first start it refuses, and later it refuses a team that nobody added.

The update owns composition and native enrollment; `bot create` only writes source.

### Step 4: Telegram setup (if applicable, once the bot runs)

Guide the user through creating a Telegram bot:

1. Open Telegram and message `@BotFather`
2. Send `/newbot`
3. Choose a display name (e.g., "My Fleet Engineer")
4. Choose a username (must end in `bot`, e.g., `my_fleet_eng_bot`)
5. Copy the token BotFather returns
6. Paste the token (claudfather validates via `curl https://api.telegram.org/bot<TOKEN>/getMe`)
7. Add the token to the fleet's `.env` file as `TELEGRAM_TOKEN_<BOTNAME>` (uppercase, underscores)
8. Disable group privacy: BotFather -> `/mybots` -> select bot -> Bot Settings -> Group Privacy -> Turn off
9. Add the new bot to the fleet's Telegram group
10. Set the bot's `channels` and `telegram` in the team's fleet.yaml, then the operator applies that with `claudlobby config apply`

If the user does not have a Telegram token yet, that is fine. The bot works without Telegram.

### Step 5: Verify

1. Inspect `claudlobby --fleet <name> bot status <bot-name>` for the selected bot's native and session state.
2. If Telegram is configured, confirm the bot responds to a test prompt.

## Instructions

1. Guide conversationally. Ask one or two questions at a time, not all at once.
2. Provide sensible defaults based on the described role.
3. If the user does not have a Telegram token yet, skip Step 4 and note they can configure it later.
4. After the update, check the bot's native enrollment and session readiness before reporting it as running.
5. Report success with the new bot's name, expertise, model, and directory path.

$ARGUMENTS
