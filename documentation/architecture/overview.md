# Architecture

Claudlobby composes and supervises a team of Claude Code agents on one host. It reads a private fleet declaration and the managed Git library, then publishes the selected instructions, tools, identities and permission grants into each bot's runtime directory. Codex execution is tracked in [#2149](https://github.com/Claudfather/Claudlobby/issues/2149) and current fleet validation refuses it.

Claudlobby owns fleet configuration, policy and supervision. Fleet skills cover operations such as dispatch, status and restart. clauDNA provides engineering workflows, Claudron holds durable knowledge, and Claudosseum owns evaluation. Claudlobby can configure a Claudosseum tenant for a bot. The Plane keeps its operational records on the host. The optional website owns the account and every screen. The host retains its own authority and records. [Website and host boundary](website-boundary.md)

## The four layers

```
1. library/                  — composable building blocks in managed Git
2. fleet.yaml, projects.yaml  — private team declaration and optional project scope
3. runtime/                  — published bot configuration under the data root
4. host                      — systemd or launchd supervises published bots
```

```
fleet.yaml          →  managed Git host update  →  runtime/bots/<name>/
library/                                         ├── CLAUDE.md      (composed instructions)
  expertise/                                     ├── bot.conf       (env vars, sourced at startup)
  skills/                                        ├── .mcp.json      (MCP server config)
  connectors/                                    ├── .claude/       (settings.local.json, installed skill copies)
  guardrails/                                    ├── *.service      (systemd unit, Linux)
  protocols/                                     ├── *.plist        (launchd unit, macOS)
  resources/                                     ├── memory/        (bot-owned persistent state)
  lessons/                                       ├── data/          (bot-owned data — mutable, never regenerated)
  principles/                                    ├── tools/         (composited scripts — generated, never hand-edited)
  permissions/                                   ├── logs/          (bot log files)
  post_actions/                                  └── projects/      (git checkouts, gitignored)
  tools/
  voices/
templates/claude.md.j2
```

The compositor reads `fleet.yaml` (which declares bots, their expertise, skills, MCP servers, guardrails, etc.) and assembles each bot's directory from the shared `library/`.

### 1. `library/` — building blocks

The library contains role definitions, skill packages and tool wiring.

```
library/
├── expertise/          orchestration.md, software-engineering.md, code-review.md, …
├── skills/             dispatch/, lifecycle/, prs/, fleet-status/, sweep/, …
├── connectors/         github/, notion/, vercel/, … (one folder per service: its server, keys, tools and guide)
├── guardrails/         no-push-main.md, pii-protection.md, no-fabrication.md, …
├── protocols/          report-back.md, dispatch.md, telegram-routing.md, …
├── resources/          timezone.md, … (reference docs composed into CLAUDE.md)
├── lessons/            tmux-dispatch-shell-expansion.md, … (learned patterns)
├── principles/         consolidate-dont-fork.md, … (design principles)
├── permissions/        access.json.template (permission templates)
├── post_actions/       (post-task lifecycle hooks — e.g. pre-stop handoff, daily wrap-up)
├── tools/              tool.yaml + Jinja template per tool, rendered into <bot_dir>/tools/
└── voices/             optional personality overlays
```

**Expertise** files describe the work expected of a role. Optional voice files shape how the bot communicates.

**Skills** are slash-command-style packages. Each skill is a directory with a `SKILL.md` (and optional helpers). The updater publishes a copy under each selected bot’s `.claude/skills/`. Update the authored source and publish through the managed Git updater. [Skill publication](../fleet-update-lifecycle.md#refreshing-a-skills-installed-copies)

**Connectors** are the services a bot can use, one folder each: `connector.yaml` holds the MCP server (if there is one), the keys and the tools, with `${ENV_VAR}` placeholders, and `guide.md` is the text a bot reads. The compositor merges the servers a bot lists into a single `.mcp.json` per bot. [The format](../../library/connectors/README.md)

**Guardrails** are composable rule sets (`no-push-main`, `pii-protection`, `dbt-safety`). Each is appended to the bot's CLAUDE.md as a self-contained section.

**Protocols** are reusable communication and workflow patterns (`report-back`, `dispatch`, `telegram-routing`, `consensus-loop`). Same append model as guardrails.

#### Key concepts

- **Expertise** — Role definitions (e.g. `software-engineering`, `orchestration`, `code-review`). Each bot gets one or more. This is who the bot is.
- **Skills** — Composable slash-command packages in `library/skills/<name>/SKILL.md`. What the bot can do.
- **Guardrails** — Safety rules composed per-bot (e.g. `no-push-main`, `snowflake-read-only`).
- **Protocols** — Reusable workflow patterns (dispatch, review-flow, context-management).
- **Plugins** — Claude Code plugins selected for the fleet. `claudna@Claudfather` is selected by default. The operator can omit the defaults, add plugins or require already installed artifacts. [Plugin configuration](../fleet-yaml-schema.md#fleetplugins)
- **Voices** — Optional personality overlays in `library/voices/`.

### 2. `fleet.yaml` — the recipe

```yaml
fleet:
  name: my-fleet
  service_prefix: com.example.claudlobby
  telegram_group_chat_id: "-1001234567890"

  defaults:
    model: opus
    effort: xhigh
    guardrails: [no-push-main, pii-protection]
    protocols: [report-back, telegram-routing]

  teams:
    main:
      manager: lead
      workers: [eng-1, reviewer-1]

  bots:
    lead:
      expertise: [orchestration]
      voice: voices/lead.md
      skills: [dispatch, fleet-status, lifecycle]
      connectors: [github, notion]
      telegram:
        handle: my_lead_bot
        token_env: TELEGRAM_TOKEN_LEAD
        require_mention: false

    eng-1:
      expertise: [software-engineering]
      connectors: [github]
      telegram:
        handle: my_eng_1_bot
        token_env: TELEGRAM_TOKEN_ENG1
        require_mention: true
```

Defaults flow into every bot. Lists (skills, guardrails, protocols) accumulate; scalars (model, effort) override.

`teams` exist so the compositor can inject a "Fleet You Manage" roster table into manager personas — that's how a manager bot knows who its workers are.

See [`fleet-yaml-schema.md`](../fleet-yaml-schema.md) for every field.

`fleet.yaml` is the middle of **three config tiers**: package-owned
[`system.yaml`](../system-yaml-schema.md) governs HOW the platform runs (host
jobs, per-fleet defaults), `fleet.yaml` governs WHO the bots are, and optional
[`projects.yaml`](../projects-yaml-schema.md) declares the work and project scope. Review-tier projects derive their working directory from an authorized repository or an explicit local project. See the [first-team examples](../first-team-setup.md).

### 3. Generated bot directories

The managed Git checkout and Python environment live under the installation directory. Bot runtimes live under the separate data root, either at `runtime/bots/<name>/` in root mode or at `local/<fleet>/runtime/bots/<name>/` in a fleet overlay. A bot directory contains the following files and directories.

```
runtime/bots/<name>/
├── CLAUDE.md                ← composed from expertise + voice + all library sections
├── .mcp.json                ← merged from the servers in library/connectors/
├── bot.conf                 ← env exports for claudlobby/_runtime_scripts/start-bot.sh
├── .claude/
│   ├── settings.local.json  ← memory dir, permissions, sandbox, hooks
│   └── skills/              ← installed copies of selected skills
├── memory/                  ← bot-owned persistent state
├── data/                    ← bot-owned data + scripts
├── tools/                   ← composited scripts (0755, generated — never hand-edited)
├── logs/                    ← bot log files
├── projects/                ← git checkouts (gitignored)
├── <service_prefix>.<name>.service   ← systemd unit (Linux)
└── <service_prefix>.<name>.plist     ← launchd plist (macOS)
```

#### CLAUDE.md composition order

```
 1. Voice overlay              inserted after H1 (if voice: set)
 2. Expertise                  library/expertise/<name>.md (concatenated)
 3. Fleet Mission              from fleet.yaml fleet.mission: field (plus the fleet.mission_file charter or pointer)
 4. Mission                    from fleet.yaml bots.<name>.mission: field
 5. Autonomous Runner          "Your Continuous Job" section (if bot.autonomous_runner: set)
 6. Scope                      from fleet.yaml scope: field
 7. Shared Documentation       Claudron vault guidance (if a vault is wired), else the fleet-shared docs index (if shared_docs_path: set)
 8. Model strategy             from fleet.yaml model_strategy: field
 9. Org structure              auto-generated from reports_to/manages
10. System orientation         fixed, every bot
11. Pasted-text dispatches     fixed, every bot
12. Commands that need root    workers only
13. Fleet roster               auto-generated for managers (from teams)
14. Workstreams                the fleet manager only
15. Projects                   auto-generated for managers (from projects.yaml, else derived from the bots)
16. Resources                  library/resources/<each>.md
17. Integrations               library/connectors/<each>/guide.md, in the order of the names
18. Principles                 library/principles/<each>.md
19. Permissions                library/permissions/<each>.md
20. Protocols                  library/protocols/<each>.md
21. Guardrails                 library/guardrails/<each>.md
22. Lessons                    library/lessons/<each>.md
23. Post-actions               library/post_actions/<each>.md
24. Fleet-ops guide            library/skills/fleet-ops, without its frontmatter
```

Inspect the generated file to see the instructions the bot receives, then make any intended changes in the matching authored source.

#### Templating

Expertise / protocol / guardrail files may use `{{BOT_NAME}}`, `{{BOT_ROLE}}`, `{{SERVICE_PREFIX}}`, `{{CLAUDLOBBY_ROOT}}`, `{{TELEGRAM_GROUP_CHAT_ID}}`, `{{FLEET_NAME}}` placeholders. The compositor expands them per bot.

### 4. The host — systemd / launchd

Bots run as systemd user units on Linux or launchd LaunchAgents on macOS under the installation's OS account. The selected Claude account controls provider configuration. Each bot has its own tmux server and session, so a lost server affects that bot's session. The startup owner reads the bot's `bot.conf` and applicable environment tiers before starting the selected Claude Code session. Telegram and other tool connections depend on the bot's configuration.

The managed updater publishes the unit definitions and enrolls approved consumers. Follow [Getting started](../getting-started.md) to prepare the first fleet, review the retained request and approve startup. Use the stable CLI and explicit data root for later updates and lifecycle operations. [Managed Git delivery](../fleet-update-lifecycle.md#managed-git-delivery)

## Templates and setup seeds

| Authored file | Who uses it | Path under `claudlobby/_resources/` in a wheel |
| --- | --- | --- |
| [`templates/claude.md.j2`](../../templates/claude.md.j2) | The compositor uses this master template to arrange the sections of each bot’s `CLAUDE.md`. A fleet’s own `templates/claude.md.j2` takes precedence. | `templates/claude.md.j2` |
| [`missions/fleet.md.seed`](../../missions/fleet.md.seed) | Operators copy this optional charter by hand. The compositor resolves `fleet.mission_file` relative to the fleet’s own `fleet.yaml`. | `seeds/missions/fleet.md.seed` |
| [`examples/teams/<team>/fleet.yaml`](../../examples/teams/) | `fleet setup --template` reads a complete starting declaration. These files also serve as public examples. | `seeds/examples/teams/<team>/fleet.yaml` |

The [team choices](../../claudlobby/commands/_setup_parsers.py) identify the seeds by name. The [workspace starter](../../claudlobby/plane/starter_team.py) uses
`project-team`, the typed guide uses `local-project`, and the [`revenue-web-app` example](../../examples/teams/revenue-web-app/README.md)
uses an explicit GitHub repository. The [team builder](../../claudlobby/team_from_choices.py) draws bots from
`project-team`, `product-engineering`, `data-platform`, `platform-upkeep`, `online-store` and `chief-of-staff`.
Each seed describes a whole fleet. Its reusable parts, such as expertise and guardrails, belong in `library/`.

Managed Git installations read these files directly from the selected checkout. The [build](../../setup.py)
records the source paths in the source distribution and copies the files into the wheel.
Edit each file at its authored path. Keep private charters such as `missions/fleet.md` with the fleet.
List only the exact shipped seed files in the build inventory.

## Updating authored configuration

Change role instructions, skills and policy in the library or private fleet overlay. Capture durable lessons in Claudron when configured. If an installed file has drifted, use `config diff --bot` to identify the changed output without exposing its contents, then carry any intended change back into the authored source. The next approved publication replaces owned artifacts and preserves mutable bot-owned state.

An ordinary `host update apply` prepares and dispatches an update to a reviewed source. `config apply` does the same for edited settings, at the installed version. Inspect the operation with `host update status` and continue the original request after an interruption. [Managed Git delivery](../fleet-update-lifecycle.md#managed-git-delivery)

## The observable plane

The Plane records the fleet's work in a typed SQLite database on the host. Runtime hooks and commands report events through the recorder’s Unix socket. Claudlobby answers reads of those records and serves no page but the window that takes a key: every other screen belongs to the website, and its actions need an authorized host session and the matching local grant. [Observable Plane](observable-plane.md) · [Website and host boundary](website-boundary.md)

The canonical `claudlobby task admit` and `task assign` commands record work. `assignment deliver` sends the committed assignment, and `assignment progress|block|return|complete|fail` records a linked worker report. `message send` and `fleet reports submit` handle ordinary and unlinked communication.

The recorder, this computer's local reads and related sweeps are host jobs enrolled by default. Inspect their switches with `claudlobby host doctor --switches`. Records for preparation, startup, delivery and completion describe different stages. An operator evaluates the result against the team's assigned work. [System defaults](../system-yaml-schema.md#defaults-the-rule)

## Validation

`claudlobby config validate` is permissive by default:

- **Hard error** — bot references an `expertise` that doesn't exist (can't generate without a base)
- **Hard error** — `fleet.yaml` is invalid YAML or missing required keys
- **Warn** — bot references a skill / connector / guardrail / protocol that doesn't exist (skipped)
- **Warn** — MCP fragment uses `${FOO}` but `FOO` is unset (bot boots; MCP server fails loudly at runtime)
- **Warn** — `voice:` path doesn't exist (bot uses persona's default tone)
- **Warn** — `telegram.token_env` env var is unset (bot won't connect to Telegram)

Pass `--strict` to make warnings into errors (CI use).

## Implementation

Python parses the fleet declarations, composes runtime files and owns the Plane event model. Shell runtime scripts handle the host-facing lifecycle around tmux, launchd, systemd and tool calls. See [the module map](module-map.md) and [runtime script reference](../runtime-script-reference.md).
