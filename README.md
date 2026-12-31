# claudlobby

Claudlobby runs a team of specialist agents on a computer you control. Give the team a responsibility and a project scope, then use its task records to follow assignments, results and recovery across sessions. See the [project mission and roadmap](PROJECT_MISSION.md).

The managed runtime runs Claude Code. Codex adapter work is tracked in [#2149](https://github.com/Claudfather/Claudlobby/issues/2149), and current fleet validation rejects Codex execution.

## Why a compositor

Reusable role definitions, fleet skills, tool wiring and policy live in `library/`. The operator's `fleet.yaml` selects them, and optional `projects.yaml` declares the team's work and project scope. The managed Git updater composes and publishes each bot's runtime directory under the private data root.

## What it changes on your machine

The [setup walkthrough](documentation/getting-started.md) prepares one managed Git checkout and final Python environment, then stages the first fleet through the common updater. Manual preparation starts no agents. **Continuing the approved operation can install native units and start supervised processes.** The manual setup commands leave system packages, Linux lingering and Claude Code installation to the operator. Separate guided preinstall components have their own approval and platform requirements. The Ubuntu system preinstall can provision system tools, a team account and user lingering with root authority. Its native and cold qualification remain open. [Preinstall components](documentation/architecture/module-map.md)

| Change | Where | Made by |
|---|---|---|
| Managed source, environment and stable CLI/updater entries | The explicit installation directory: `src/`, `env/`, `bin/` | stdlib bootstrap / the same `host setup` preparation owner |
| Authored manifests, committed configuration, update receipts and Plane state | The separate data root, including `local/` and `state/` | `fleet setup --plan-only`, `host update continue`, and runtime owners |
| Bot services, fleet timers and host jobs running as the installation user | The observed user-unit directory | The updater through the native supervisor adapter |
| Claude Code plugins at user level | The installation user’s Claude plugin configuration and cache (default `~/.claude/plugins/`) | `plugin_ensure` in `claudlobby/_runtime_scripts/lib-common.sh`, used by bot startup under the default plugin policy. Other sessions sharing that configuration can also be affected |
| Your Claude Code consent settings | `~/.claude/settings.json`, or the selected Claude config directory | Each start (`seed_permission_consent` in `claudlobby/_runtime_scripts/lib-common.sh`) sets `skipAutoPermissionPrompt` and `skipDangerousModePermissionPrompt`; malformed JSON is replaced with those keys, and a copy stays beside it as `settings.json.unreadable-…` |
| Configured Telegram channel access list | `~/.claude/channels/telegram-<handle>/access.json` under the installation user’s home | The staged configuration reconciles existing entries and publishes a mode 0600 file |
| Optional managed channel approvals | `/etc/claude-code/managed-settings.json`, or `/Library/Application Support/ClaudeCode/managed-settings.json` | Explicit operator `host channels approve`; preserves existing keys, requires pre-existing administrative write access and never invokes `sudo` |
| MCP package downloads | `state/mcp/` in the data root, and npm's and uv's cache directories | The updater, a daily job and an explicit `host cache warm`; the first MCP launch may otherwise download packages |

**After startup, enrolled jobs keep running.** `claudlobby/system.yaml` declares the defaults and `claudlobby host doctor --switches` exposes their state. Claude updates can update the user's shared CLI; plugin refreshes can affect shared plugin installs. The browser reaper targets verified automation leftovers. Sibling repository updates remain opt-in. The retired `pull-root` job is not installed by this release; an already-installed old puller must be held and retired through the reviewed conversion procedure. [Existing-host conversion runbook](documentation/existing-host-release-conversion.md).

This computer's local reads answer read-only JSON on `127.0.0.1:8899`, with no page, and the recorder accepts events through `<data-root>/state/plane/ingest.sock`. Every screen but the window that takes a key belongs to the optional website. Sending messages, nudging tasks and submitting feedback from it require a valid host session and the corresponding local action grant. [Website and host boundary](documentation/architecture/website-boundary.md)

**Where secrets live**

- `.env` files resolve in host, root, fleet, then bot order, with the most specific assignment winning (`claudlobby/_runtime_scripts/env-tiers.sh`). Keep fleet tokens in the data overlay. `claudlobby config explain KEY` reports provenance without printing secret values.
- Claude Code's login lives in its config directory. Bots using the default Claude account share the installation user's Claude configuration. Alternate accounts select a different Claude configuration directory. Bot processes still run as the OS user that owns the installation.
- A GitHub App identity uses its explicitly configured credentials and private key; see [GitHub App setup](documentation/runbooks/github-app-setup.md).

## What leaves your computer

- **Anthropic.** Each bot is a Claude Code session: what you and the team write, and the files and command output a bot reads, go to Anthropic under your Claude account. By default Claudlobby [turns off](documentation/fleet-yaml-schema.md#botsnamedisable_nonessential_traffic) Claude Code's error reports, surveys, `/bug` and self-update, but not its telemetry. A team's manager has [remote control](documentation/fleet-yaml-schema.md#botsnameremote_control) on, so your Claude account can reach that session, unless the team file says `remote_control: false`, as the ready-made teams do.
- **Services you give a team.** GitHub or another Git remote, Telegram and each connector (MCP server) get what a bot sends them, with that service's key. With Telegram set up, Claudlobby's own jobs send alerts there too. Plugins and connectors may send more by themselves. A bot can also reach anything else its [permissions](#safety-model) allow.
- **Jobs that run by themselves.** Every hour the keys your bots need are tested with their providers. Every day Claudlobby asks Git for newer releases of itself and updates Claude Code from npm. Plugins, connector packages and installs are downloaded from GitHub, npm, PyPI and Anthropic.
- **The website, only if you connect it.** Your browser talks to your computer directly over Tailscale, not through the website's servers. Tailscale's web certificate puts the computer's full name in a [public log](https://tailscale.com/kb/1153/enabling-https). claudfather.ai keeps your account and your computer's name and address, and your computer fetches the website's public keys from it. The command line needs no website account. [Website and host boundary](documentation/architecture/website-boundary.md)

Claudlobby itself sends no analytics about you or your team to its makers. Each service's own terms: [Anthropic](https://www.anthropic.com/legal/privacy) and [Claude Code's data use](https://code.claude.com/docs/en/data-usage), [GitHub](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement), [Telegram](https://telegram.org/privacy), [Tailscale](https://tailscale.com/privacy-policy), [claudfather.ai](https://claudfather.ai/privacy).

## Safety model

**A bot is a Claude Code session that can run shell commands as the installation's OS user.** The selected Claude account controls provider configuration and credentials. Operating-system access follows the user running the native services.

**What a bot can do**

- **Run shell commands without asking.** The default permission mode is `acceptEdits` (`claudlobby/composer.py`), but an allowed tool runs without a prompt. `allow_all: true` in `library/expertise/software-engineering.md` allows every tool, bare `Bash` included (`ALL_TOOLS` in `claudlobby/composer.py`), and the seed bot's `library/expertise/setup-assistant.md` allows `Bash` as well. `fleet.yaml` can also set `permission_mode: auto` or `dangerously_skip_permissions: true` (`fleet.yaml.example`).
- **Act as the installation user.** Its OS permissions may let a bot read and change sibling files and the account's shell startup files.
- **Inherit the installation user’s privileges.** The account’s `sudo` rules, groups and desktop polkit grants all matter.
  - **`sudo` that asks for no password.** On a host where `sudo -n true` succeeds for the installation account, every bot has root. Raspberry Pi OS sets this up for its first user, and lets one password typed for `sudo` count for every process of that user until it times out. The [Pi setup guide](documentation/runbooks/pi-setup-guide.md#the-sudo-defaults-every-bot-inherits) names the file behind each.
  - **Groups that are root by another name.** Membership in groups such as `docker`, `lxd` and `disk` can confer root-equivalent rights. The [Docker integration](documentation/integrations.md#docker) has you join that group.
  - **What polkit lets your desktop session do.** When the installation account is logged in at the desktop, polkit can grant its bots the same privileges. On a Raspberry Pi OS desktop, that lets any bot reboot or power off the host and change its network connections with no password. The Pi setup guide shows [how to ask polkit what a bot may do](documentation/runbooks/pi-setup-guide.md#ask-polkit-what-a-bot-may-do).
- **Use credentials available to the installation user.** Each bot's session receives its applicable `.env` tiers and uses the selected Claude account. The bot can also access files and CLI logins reachable by the same OS user.
- **Take instructions over Telegram when configured.** A new channel access file uses a DM allowlist and adds `human_telegram_id` when configured. A newly added group starts with an empty sender list, which the plugin treats as allowing any group member, subject to the mention setting. Reconciliation sets the DM policy and the configured group's mention rule, adds the configured human ID, and preserves existing DM and group allowlists, extra groups and pending entries. Changing the human ID therefore leaves earlier entries in place.
- **Follow your own Claude Code settings.** Bots using the default Claude account read that OS user's `~/.claude/settings.json`. Any allow rule added there can affect those bots.

**What bounds them**

- **Deny rules**, in each bot's `.claude/settings.local.json`. Every bot is denied Read and Edit of its fleet siblings' directories (`claudlobby/composer.py`), plus any `tools.deny` in `fleet.yaml`, and `isolation.shared_config: true` adds transcripts, credentials and the `.env` files (`claudlobby/isolation.py`). These rules gate Claude Code's own tool calls, including the Read tool and shell commands with literal paths (`library/guardrails/permissions-are-not-a-control.md`). Interpreters, scripts, hooks, timers and MCP servers still have the installation user's OS access (`claudlobby/isolation.py`).
- **A `sudo` deny for workers** (#2464). Each worker's composed permissions deny `sudo`, `sudoedit`, `su`, `pkexec`, `doas` and `run0`, and the fleet manager's do not. A worker's `CLAUDE.md` tells it to stop and report when the deny refuses one, so its root steps go to its manager or to you. The guard relies on tool matching. The installation user's underlying privileges still apply. The [permissions model](documentation/decisions/permissions-model.md#workers-privilege-denies-role-keyed) lists what it catches and what it misses.
- **System hooks are enabled by default.** Set `fleet.system_defaults.hooks: false` to omit the system hooks while keeping explicitly configured fleet and bot hooks. `claudlobby/_runtime_scripts/gh-mention-guard.sh` rewrites `@` mentions out of GitHub-bound text, and `claudlobby/_runtime_scripts/vault-git-guard.sh` refuses git state rewrites (checkout, rebase, reset and the like) inside a Claudron vault. Other default hooks guard against credential printing and signals to unrelated processes, or record activity.
- **Policy guidance.** The seed's `no-push-main`, `no-destructive-git`, `pii-protection` and `no-fabrication` are instructions in the generated `CLAUDE.md`. The first two also refuse the usual spellings of a push to `main` or `master` and of a forced push. Use repository branch protection to enforce the push policy.
- **The sandbox is off in the seed** (`sandbox: enabled: false` in `fleet.yaml.seed`). The `sandbox:` block turns Claude Code's sandbox on (`documentation/fleet-yaml-schema.md`).
- **Your tokens' scope.** A bot can do on GitHub, Telegram or any other service what the token it holds allows.

Run the fleet under a dedicated OS account to limit access to your files and credentials. Account privileges still apply, including `sudo`, privileged groups and desktop policies, so that account should have no `sudo` rules, be in none of the root-equivalent groups above, and not be the account logged in at the desktop. Give the fleet scoped tokens, limit Telegram groups to people trusted to direct the agents, and turn the sandbox on.

## Quick start

Follow [Getting started](documentation/getting-started.md) for host prerequisites, the trusted source and ref, and separate installation and data directories. The guide uses the stable CLI's `host setup` to check native prerequisites after installation preparation.

Verify provider sign-in and project access before `fleet setup --plan-only`. Review the retained request, candidate configuration and native consumer scope before approving startup and running `host update continue`. Inspect `host update status` after an interruption and continue the original request.

The [first-team guide](documentation/first-team-setup.md) includes a lead, engineer and reviewer template for an approved repository or local project. Teams without Telegram channels need no Telegram credentials. The host has support for a marked browser approval and one recorded setup goal. The managed Git browser first-team journey still awaits cold-host acceptance. [Website and host boundary](documentation/architecture/website-boundary.md)

A prepared update records a candidate configuration. Verify native startup and message delivery separately, then review the first result against the team's assigned work before treating it as useful. For an existing sealed host, use the [reviewed conversion procedure](documentation/existing-host-release-conversion.md).

## Architecture

```text
Managed Git source and library + private fleet and project declarations
  → managed updater → committed configuration and copied runtime files
  → native user services → one Claude Code session per bot on private tmux
  → host Plane → task, conversation and result records
```

Each generated runtime contains the bot's instructions, environment, tool wiring, permission settings and installed skill copies. Native user services supervise the sessions. The optional website draws the screens. [Architecture overview](documentation/architecture/overview.md)

## CLI

Use the installation's stable CLI and the explicit data root. These examples use `CLI` and `DATA` from [Getting started](documentation/getting-started.md), along with the authored fleet and bot names.

```bash
"$CLI" --root "$DATA" --fleet "$FLEET" config validate
"$CLI" --root "$DATA" --fleet "$FLEET" config diff --bot "$BOT"
"$CLI" --root "$DATA" --fleet "$FLEET" fleet status
"$CLI" --root "$DATA" --fleet "$FLEET" bot status "$BOT"
"$CLI" --root "$DATA" host update status --json
```

For a later change to your settings, run `"$CLI" --root "$DATA" config apply`. For a later version of Claudlobby, `"$CLI" --root "$DATA" host update apply` prepares and starts the update, shows what it does and says how it ended. Add a full commit after `apply` to choose the version yourself. Review the inputs before running it. [Managed Git delivery](documentation/fleet-update-lifecycle.md#managed-git-delivery)

## What this repo gives you

- `library/` includes 54 expertise profiles, 54 skills, 26 connectors, 29 guardrails and 40 protocols.
- `claudlobby` is the installed CLI and compositor. `claudlobby/_runtime_scripts/` provides the supervised runtime, and `harness/` holds development and measurement instruments.
- `fleet.yaml.example` shows how to declare roles, capabilities and optional integrations.

Install Claude Code and verify sign-in for the account the team will use. The bundled fleet skills operate the fleet. The clauDNA plugin supplies engineering workflows and is selected by default. Set `fleet.plugins.include_defaults: false` to omit the built-in plugin defaults. A separate user-level `~/.claude/skills/` install is optional and managed by the operator. [Plugin configuration](documentation/fleet-yaml-schema.md#fleetplugins)

Configure Telegram only for bots using it. Supply the bot handle, token environment variable and chat configuration through the fleet and private environment. Complete the Telegram plugin and channel prerequisites for the selected Claude account. [Telegram setup](documentation/fleet-yaml-schema.md#botsnametelegram)

GitHub is optional. The ordinary CLI route uses the installation user's authenticated `gh`; the separate GitHub MCP fragment uses `GITHUB_PAT` when selected. A fleet can opt in to GitHub App identity with short-lived installation tokens. [GitHub App setup](documentation/runbooks/github-app-setup.md)

## Updating instructions and skills

Put reusable fleet behavior in the authored library and fleet-specific behavior in the private overlay. Capture durable lessons in Claudron when configured. Use `config diff --bot` to identify drift in committed generated files and carry intended changes into their authored source before the next reviewed update. The updater replaces owned generated files, including installed skill copies, and preserves bot-owned `memory/` and `data/`. [Skill publication](documentation/fleet-update-lifecycle.md#refreshing-a-skills-installed-copies)

## Hosts

Provision Git, CPython 3.10 or newer with working `venv` and `ssl`, `tmux`, `jq`, and Claude Code. Connectors that run on the host also need Node.js or uv. Native conversation continuation requires Claude Code 2.1.257 or newer. Use launchd user services on macOS or a working systemd user manager on Linux. For unattended Linux operation, have the administrator configure user lingering. Use the native installation directory reported by `host setup`. On macOS, retain the observed launchd domain as well. [Host prerequisites](documentation/getting-started.md#prerequisites)

## Status

Managed Git installation and updates own fleet composition, publication and supervision. Existing sealed installations have a separate conversion path. Git roster moves and bot removal remain unsupported. See the [roadmap](PROJECT_MISSION.md) for work toward reviewed results, recovery and recurring responsibilities.

## License

Licensed under the [Apache License, Version 2.0](LICENSE). The copyright and MIT License notices for earlier contributions are in [NOTICE](NOTICE).
