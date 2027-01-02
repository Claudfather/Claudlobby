# fleet.yaml — schema reference

`fleet.yaml` is the recipe. It tells the compositor which bots to compose, which library pieces to assemble, and how to wire them up. One file at the repo root, hand-edited or, before the team first starts, authored with `claudlobby bot create`; `bot add` adds a bot to a running team. Source edits reach a host only through the managed Git update: apply them with `claudlobby config apply`, which asks you before anything stops, inspect it with `host update status`, and continue an interrupted one with `host update continue` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). It stays on the installed version; `claudlobby host update apply` takes a new one, and every running bot stops and starts again. `config diff` reports drift of published output only, never edited authored source. First-fleet preparation (`fleet setup --plan-only`, then the original operation continues) is in [Getting started](getting-started.md).

## Top-level shape

```yaml
fleet:
  name: <fleet-name>                    # the team's id: letters, digits, - and _
  display_name: <text>                  # OPTIONAL — the name people see, in any script
  manager: <bot-id>                     # REQUIRED — exactly one bot declared below
  service_prefix: <reverse-domain>      # e.g. "com.example.claudlobby" — used for service unit names
  telegram_group_chat_id: "<chat-id>"   # default group; bots can override per-bot
  human_telegram_id: "<user-id>"        # OPTIONAL — human's Telegram ID for DM allowlisting
  external_hosts: [mini]                # OPTIONAL — labels for the fleet's offline host list

  mission: <one paragraph>              # OPTIONAL — fleet-level goal anchor, composed into EVERY bot
  mission_file: <relative-path>         # OPTIONAL — fuller charter (managers compose it in full); REQUIRES mission

  accounts:                             # OPTIONAL — alternate Claude Code config dirs (multi-auth)
    default: ~/.claude
    work: ~/.claude-work

  system_defaults: true | false | { enabled: bool, hooks: bool, timers: bool, observability: bool, guardrails: bool, protocols: bool, skills: bool, resources: bool }
                                         # OPTIONAL — gate system.yaml injection into defaults (default: true)

  defaults:                             # applied to every bot unless overridden
    model: opus | sonnet | haiku | fable   # or a pinned model ID, e.g. claude-opus-4-8
    effort: low | medium | high | xhigh | max
    agent_cli: claude | codex            # agent CLI (default: claude; codex refused until #2149)
    account: default
    account_connectors: true | false    # false: no bot uses the connections of its Claude account (default: unset)
    prompt_suggestions: true | false    # CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION (default: false)
    disable_nonessential_traffic: true | false  # RC-safe headless trim set (default: true)
    spinner_tips_enabled: true | false  # settings.local spinnerTipsEnabled (default: false)
    preferred_notif_channel: <string>   # settings.local preferredNotifChannel (default: notifications_disabled)
    prefers_reduced_motion: true | false # settings.local prefersReducedMotion (default: true)
    expertise: [<list>]                 # appended to bot's expertise
    skills: [<list>]
    connectors: [<list>]                # the services every bot works with
    guardrails: [<list>]
    protocols: [<list>]
    resources: [<list>]
    lessons: [<list>]
    principles: [<list>]
    permissions: [<list>]
    post_actions: [<list>]
    mission: <string>
    scope: { ... }
    model_strategy: { ... }
    telegram:                           # merged field-by-field with bot telegram
      token_env: <env-var-name>
      require_mention: true | false
    sandbox:                            # sandbox network/filesystem allowlists
      enabled: true | false             # omitted = defaults.sandbox.enabled, else false
      auto_allow_bash: true | false
      network_allowed_domains: [<list>]
      filesystem_allow_write: [<list>]
    tool_permissions:                   # tool allow/deny defaults
      deny: [<tool>, ...]
      allow: [<tool>, ...]
    hooks:                              # Claude Code hooks for fleet-wide observability
      <EventName>:
        - command: <shell-command>
          matcher: <tool-pattern>

  teams:                                # OPTIONAL — groups under the fleet manager
    <team-name>:
      manager: <bot-name>               # must equal fleet.manager
      workers: [<bot-name>, ...]

  bots:                                 # REQUIRED — one entry per bot
    <bot-name>:
      name: <bot-name>                  # OPTIONAL — defaults to dict key; letters, digits, - and _
      display_name: <text>              # OPTIONAL — the name people see, in any script
      made_from: <mark>                 # OPTIONAL — which offered bot it was chosen as, e.g. cast.kay; only for its face
      expertise: [<list>]               # REQUIRED — area(s) of expertise from library/expertise/
      role: <string>                    # OPTIONAL — what it does; signs its GitHub posts
      voice: voices/<file>.md           # OPTIONAL — personality overlay from library/voices/
      mission: <string>                 # OPTIONAL — one-paragraph charter
      reports_to: <bot-name>            # OPTIONAL — organizational reporting metadata
      manages: [<bot-name>, ...]        # OPTIONAL — organizational reporting metadata
      scope:                            # OPTIONAL — operational boundary
        org: <github-org>
        repos: [<repo>, ...]
        snowflake_targets: [<target>, ...]
      model_strategy:                   # OPTIONAL — escalation rules
        base: <model>
        escalate_to: <model>
        escalate_when: <human-readable rule>
        compact_when: <human-readable rule>
        explore: <model>                # subagent model for Explore agents
        plan: <model>                   # subagent model for Plan agents
        general: <model>                # subagent model for general-purpose agents
      account: <account-key>
      model: <model>
      effort: <effort>
      agent_cli: <agent_cli>
      skills: [<list>]                  # appended to defaults.skills
      connectors: [<list>]              # added to defaults.connectors
      guardrails: [<list>]
      protocols: [<list>]
      resources: [<list>]
      lessons: [<list>]
      principles: [<list>]
      permissions: [<list>]
      post_actions: [<list>]
      env: { <KEY>: <value>, ... }      # bot-specific env exports (merged into bot.conf)
      secret_files: { <ENV_VAR>: <fleet-relative-path>, ... }  # OPTIONAL — secret file paths, anchored on FLEET_ROOT
      tools: [<list>]                   # OPTIONAL — library/tools/ refs (composited scripts)
      tool_permissions:                 # OPTIONAL — tool allow/deny
        deny: [<tool>, ...]
        allow: [<tool>, ...]
      hooks:                            # OPTIONAL — per-bot hooks (appended to fleet defaults)
        <EventName>:
          - command: <shell-command>
            matcher: <tool-pattern>
      mounts:                           # OPTIONAL — symlinks to external host paths
        <name>: /absolute/host/path
      telegram:
        handle: <bot-handle>
        token_env: TELEGRAM_TOKEN_<X>
        require_mention: true | false
        chat_id: "<override>"
      startup_prompt: <string>
      dangerously_skip_permissions: true | false  # OPTIONAL — opt into --dangerously-skip-permissions (default: false → acceptEdits)
      skip_auto_permission_prompt: true | false          # OPTIONAL — settings.local skipAutoPermissionPrompt (default: true)
      skip_dangerous_mode_permission_prompt: true | false # OPTIONAL — settings.local skipDangerousModePermissionPrompt (default: true)
      skill_overrides: {<skill>: "<state>"}  # OPTIONAL — settings.local skillOverrides, merged per skill (default: {auto-mode-setup: "off"})
      auto_compact_window: auto | <tokens>  # OPTIONAL — settings.local autocompact window, 100000 to 1000000 (default: 700000)
      remote_control: true | false        # OPTIONAL — run with --remote-control (default: true for the fleet manager, false for every other bot)
      account_connectors: true | false    # OPTIONAL — false: the bot doesn't use the connections of its Claude account (default: unset, Claude Code decides)
      prompt_suggestions: true | false    # OPTIONAL — autocomplete suggestions (default: false)
      channels: [<list>]                  # OPTIONAL — channel plugins (Claude defaults to Telegram, Codex to [])
      extra_flags: [<string>, ...]        # OPTIONAL — additional Claude CLI flags
      claudna_version: <string>           # OPTIONAL — version hint exported as CLAUDNA_VERSION; does not pin the plugin
      claudron_vault_path: <string>       # OPTIONAL — Claudron vault path for this bot
      claudron_session_loop: true | false # OPTIONAL — tri-state; default follows claudron_vault_path presence
      claudosseum_tenant_id: <string>     # OPTIONAL — Claudosseum telemetry tenant
```

## Field reference

### `fleet.name` / `fleet.service_prefix` / `fleet.telegram_group_chat_id`

Cosmetic + service-unit naming + default Telegram chat. Bots may override `chat_id` per-bot.

The fleet chat is also where fleet timers' alerts go. It is stamped into their units, and the runtime sends **as a bot in it** (#1771): a declared channel bot whose own chat IS the fleet chat (a bot that overrides `chat_id` is not in it). Of those, the fleet manager sends when its channel state dir holds the `.env` its token is read from; otherwise the first other one by name that holds one does, and the job's log names it and says why the manager did not (#3127). `claudlobby config validate` warns (`alert-sender`) when the configuration leaves the manager out, and doctor's `fleet-yaml` rung names that warning. A declared `fleet_pulse` pair moves only fleet-pulse's alerts and those of `fleet notify` and a failed message write (see the `fleet_pulse` block), so it does not quiet that warning for the other timers. When no bot is in the fleet chat, those alerts are **refused** and `claudlobby config validate` warns — a chat paired with a token that cannot reach it is what silenced one fleet's alerts for two months.

### `fleet.display_name` / `bots.<name>.display_name`

The name a person gave the team or the bot, such as `display_name: Zoë`: one line in any script, at most 60
characters for a team and 40 for a bot. A hidden character is refused, but for the joiners that emoji and some
scripts need. It is shown by `fleet show` and `bot show`, in the `--json` answers of `fleet list` and
`bot list`, and in the [screens' reads](architecture/front-end-contract.md). Commands and folders keep using
the team's `name` and the bot's key under `bots`, and a bot signs its commits by its own `name`. The team's
bots are told the shown names, to use them when they write to a person; there each sign of markup in a name is
a space.
Without a shown name, `fleet list`, `fleet show` and `bot show` give null, and `bot list` gives the bot's
`name`.

### `bots.<name>.made_from`

Which offered bot a person chose this one as, such as `made_from: cast.kay`: 1 to 40 lowercase letters, digits, dots or
hyphens, the first a letter. A screen uses it to keep the bot's face. It is never where a rule, a permission or a job comes
from: those are what the file itself says. `bot show --json` and the [screens' reads](architecture/front-end-contract.md)
give it back. Any mark of that form is taken; nothing checks that such a bot is offered.

### `fleet.external_hosts`

Optional list of distinct host labels, empty by default. For example, add
`external_hosts: [mini]` under `fleet`. Each label starts with a lowercase
ASCII letter, continues with lowercase letters, digits or internal hyphens,
and has at most 63 characters. The selector `local` is reserved.

After publication, `claudlobby --fleet <fleet> host list` includes `mini`.
An operator can resolve that label with `external_hosts: {mini: {ssh: team-mini}}`
in their own [host directory](key-commands.md#known-hosts). Without an entry,
the operator sees `unconfigured`. Generated bots and timers see only the local
selector and their fleet's referenced labels. Syncing the manifest through
Claudron shares names alone. A reference grants no access, imports no bots
and changes no jobs, services, startup behavior or permissions.

### `fleet.accounts`

Alternate Claude Code config directories. Useful when some bots authenticate against a different account. Bot stanza references the key (`account: work`); the generator writes `CLAUDE_CONFIG_DIR` into `bot.conf`.

### `fleet.human_telegram_id`

The human operator's Telegram user ID. When set, the compositor writes this into every bot's `access.json` `allowFrom` list, so the human can DM any bot without pending approval.

### `fleet.mission` / `fleet.mission_file`

The top of the goal hierarchy (fleet mission → project mission → the work itself). `mission` is **one paragraph** (no newlines — validator-enforced, since it renders into every bot's composed instructions): the goal anchor EVERY bot receives as a `## Fleet Mission` section, above per-bot `## Mission`. `mission_file` optionally points at a fuller charter, relative to `fleet.yaml` — managers compose its full body; workers get the paragraph plus the path (and `FLEET_MISSION_FILE` in `bot.conf`) to read on demand. `mission_file` **requires** `mission`, so a file-only config can never leave workers goal-blind. Keep real mission content in the fleet overlay (`local/<fleet>/`) — it is operator-specific and never belongs in the committed repo.

A team's and a bot's `mission` are plain words for the bot to read. Longer instructions belong in `mission_file` or in a job file.

### `fleet.plugins`

Declares Claude Code plugins that all bots in the fleet should have installed and enabled.

**Defaults:** `claudna@Claudfather` and `superpowers@claude-plugins-official` are installed by default on every fleet with their marketplaces pre-registered. No `plugins:` section needed for the baseline.

```yaml
# Minimal — defaults apply automatically, just add extras:
plugins:
  additional:
    - telegram@claude-plugins-official

# Full — custom marketplace + disable defaults:
plugins:
  include_defaults: false
  marketplaces:
    MyMarket:
      source: { source: github, repo: MyOrg/my-plugins }
  additional:
    - my-plugin@MyMarket
```

**`additional`** — Plugin identifiers in `name@marketplace` format, appended to the defaults. Deduplicated.

**`marketplaces`** — Third-party marketplace registrations, merged with defaults. The official Anthropic marketplace is built in and doesn't need a declaration. Each entry maps a marketplace name to a source descriptor (the nested `source` key is the Claude Code marketplace schema — `github`, `url`, `git`, or `local` types). The declared name must match the `name` field in the repo's `.claude-plugin/marketplace.json`: Claude Code registers marketplaces under that name, and both the start-time known-check and `plugin@name` pins in `additional` resolve through it.

**`include_defaults`** — Boolean (default `true`). Set to `false` to disable the built-in default plugins and marketplaces. It leaves out both default plugins; to keep one, list it under `additional` and its marketplace under `marketplaces`. Unusual — the validator warns when this is set.

**`startup_policy`** — `manage` (default) keeps normal startup marketplace registration and plugin installation/update. `verify-existing` retains selected plugin enablement but refuses startup unless the selected account already has readable installed artifacts for every required plugin. It performs no startup marketplace/plugin maintenance, disables automatic plugin sync and omits marketplace provisioning from bot settings. To prevent scheduled refresh as well, set `defaults.jobs.reload-fleet.enroll: false`; this policy does not change other account or Claude Code behavior. The first-team template uses both settings and leaves the default plugins off.

Each bot's generated `settings.local.json` explicitly enables its selected fleet plugins and channel plugins. Plugin keys already present in that bot's selected account `settings.json` are set to `false` when the bot did not select them, so a channel-less bot does not inherit a host-enabled Telegram plugin. `channels: []` still removes the channel flag; `isolation.shared_config` controls tool access rather than Claude's plugin settings.

### `fleet.system_defaults`

Gates how much of the package's [`system.yaml`](system-yaml-schema.md) (shared hooks, observability defaults, and job timers merged into every fleet) gets folded into this fleet's `defaults`. A value set directly in `fleet.defaults` always wins over the system tier for the same key — this field only controls whether the system tier is consulted at all.

```yaml
fleet:
  system_defaults: false   # kill switch — no system.yaml injection at all

# Per-category opt-out (all default true):
fleet:
  system_defaults:
    enabled: true          # false here == the bare `false` shorthand
    hooks: true            # merge system.yaml hooks
    timers: true           # merge system.yaml job timers
    observability: true    # merge system.yaml observability defaults
    guardrails: true       # apply default guardrails: claudlobby-dev-in-projects, no-push-main, no-destructive-git, pii-protection, no-fabrication, confirm-before-send
    protocols: true        # apply default protocols: context-management, telegram-routing and telegram-formatting (the last two only for a bot with a Telegram channel), shared-documentation, and the leaf-manager checkin default
    skills: true           # apply default skills: the status skill on every manager
    resources: true        # apply default resources: timezone
```

Guardrail and resource defaults compose **ahead of** the fleet's own `defaults:` list and the bot's stanza, in the order above. A fleet that lists the same entries first, in that order, composes the same bytes with or without its own copies. Protocol defaults compose **after** the bot's declared protocols, so a fleet that removes its copies of `context-management`, `telegram-routing` or `telegram-formatting` moves those sections to the end of its protocol list. Keep those copies where the order matters to you.

Omit the field entirely for the common case — everything defaults to `true`. Useful for a fleet that wants to supply its own hooks/observability tuning without the package defaults layered underneath.

`protocols: false` is also how a fleet opts out of the leaf-manager check-in default (see `fleet.teams`, below) — and opting out of the protocol drops the `checkin` skill its `requires:` block links too, unless the bot declares that skill directly. It drops every default protocol for every bot — `shared-documentation` / `shared-documentation-vault` included — and there is no per-bot opt-out.

`skills: false` switches off the default skills, including the manager's `status` skill and its grants. Use `bots.<name>.system_defaults: {skills: false}` for one bot. A bot that lists `status` in its own `skills` keeps it.

When the fleet leaves system defaults enabled but sets `fleet.system_defaults.hooks: false`, a Claude Code bot can request the packaged hooks with `system_defaults: {hooks: true}` in its own entry. This gives that bot the standard guards and Plane receipt hook without passing Claude commands to other runtimes. The usual merge order still applies. Omit the key to inherit the team's choice. A bot cannot turn off inherited hooks, override the fleet-wide kill switch or request the Claude pack for Codex.

For example, a Claude worker's `bot add` file can select the packaged hooks without supplying executable commands.

```yaml
name: analyst
agent_cli: claude
model: sonnet
permission_mode: acceptEdits
channels: []
expertise: [job-lookout]
system_defaults:
  hooks: true
```

### `fleet.defaults`

Applied to every bot. Merge rules by type:

- **Lists** (skills, expertise, guardrails, protocols, resources, lessons, principles, permissions, post_actions, mcp, integrations) — bot-level **appends to** defaults (deduped, order-preserved).
- **Scalars** (model, effort, agent_cli, account, mission) — bot-level **overrides** defaults.
- **Telegram** — merged **field-by-field**. Bot-level fields override individual defaults fields (e.g., a bot can override `require_mention` while inheriting `token_env`).
- **Sandbox** — lists (network_allowed_domains, filesystem_allow_write) are **unioned**; booleans (auto_allow_bash) use bot-level value.
- **Tools** — deny/allow lists are **unioned** across defaults and bot-level.
- **Hooks** — bot-level entries are **appended after** defaults per event. Same-matcher hooks group together.
- **Jobs** — `defaults.jobs` merges by job name over the system defaults (system.yaml → fleet.yaml, shallow per-entry spread; sibling jobs are preserved). Drives the composed fleet timer units. An interval job whose interval divides an hour or a day is anchored to the clock at its own second on the host, in this fleet's slot, so the fleets' copies of one job are never due in the same second; any other interval keeps `OnUnitActiveSec=` with a slot for its first run only. `randomized_delay` is for calendar jobs. See `startup_delay` in [`system-yaml-schema.md`](system-yaml-schema.md) for both.

#### `fleet.defaults.jobs.<name>.enroll`

Whether a timed job under `defaults.jobs` runs for this fleet. A job with `enroll: false` is off: its units are still composed and listed in the timers/ `DORMANT` manifest, but they are not installed, and reconcile's job-drift audit ignores them. Turn a job on:

```yaml
fleet:
  defaults:
    jobs:
      weekly-worker-restart: { enroll: true }
```

Turn off a job that is on by default the same way, with `enroll: false`.

A job's name holds its settings, written as lines under it. `claudlobby config validate`, `generate` and `config apply` refuse a job written as anything else, such as `manager-checkin: true`, and name the team's file, the setting and what to write. A name with nothing after it is refused too, except where the team's default jobs are off (`system_defaults.timers: false` or `system_defaults: false`): there it does nothing and is only warned about.

`enroll` is `true` or `false`, without quotes; leave the line out for the job's own default. `claudlobby config validate`, `generate` and `config apply` refuse any other value, `null` included, and name the team's file, the setting and what to write. A refused update stops nothing, and the computer stays at its version until the line is fixed. Reading the file still works, so `status` and the other reads still answer.

Either edit takes effect with `claudlobby config apply`, which asks you before anything stops. A job that is off here is turned off even when somebody installed it by hand, so set `enroll: true` for each such job that you want to keep. A job that is on here and that somebody removed by hand stays removed: to have it back, turn it off, apply, turn it on and apply again. See [A team's timed job, turned off or on](fleet-update-lifecycle.md#a-teams-timed-job-turned-off-or-on).

#### Defaults: what a fleet gets without asking

**A job or door is ON by default unless it states a reason to ship off** — most often that it deletes data, spends money, mutates operator source, or sends outbound to people at scale; a few rows state a different reason of their own, and each says which. A fleet that declares nothing gets the whole reaction loop — the dispatch deadline, the manager's scheduled re-check, expiry, the plane's own recording and equipment — running. What stays opt-in is listed below with the one line that arms it, and `claudlobby host doctor --switches` prints the live version of the table for a given fleet, with each row's current state and the tier that set it. `claudlobby fleet status`'s header names any reaction door turned off, so a disabled reaction is never silent.

<!-- BEGIN GENERATED: switches -->
<!-- Generated from claudlobby/switches.py — do not hand-edit. Regenerate: claudlobby host doctor --switches --markdown -->

| Switch | Ships | Scope | Carrier | Flip it with |
|---|---|---|---|---|
| `boot-brief` | **off** — standing context per session; rollout operator-held pending ratified cost | door | fleet.yaml | bots.<bot>.brief.on_start: true in fleet.yaml, then claudlobby config apply |
| `boot-capture-stamp` | **off** — no deployment gate, and more sharply than boot-capture: this half has no enrollment step at all, so a root pull reaches every bot start immediately | door | fleet.yaml env: → bot.conf | BOOT_CAPTURE_ENABLED=1 in fleet.yaml bots.NAME.env: (then claudlobby config apply; the bot reads it at its next start) |
| `claudna-harvest` | **off** — model spend (summaries) and draft-note writes through claudron capture | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.harvest: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (recorded when the bot's next session opens: bot.conf is read at session start); widen to defaults.claudna.harvest once it has run clean |
| `claudna-precompact-reflect` | **off** — it blocks: clauDNA's PreCompact hook refuses every other compaction until /claudna:capture runs, and nobody at a bot's pane runs it (#941) | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.precompact_reflect: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (from the bot's next session: bot.conf is read at session start); widen to defaults.claudna.precompact_reflect once it has run clean |
| `claudna-session-summary` | **off** — model spend (one Haiku call per sealed segment, in the background of the bot's session) | door | fleet.yaml bots.<bot> → published composition | bots.<bot>.claudna.session_summary: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (recorded when the bot's next session opens: bot.conf is read at session start); widen to defaults.claudna.session_summary once it has run clean |
| `code-audit-sweep` | **off** — model spend + outbound GitHub issues | fleet job | fleet.yaml | sweep.enabled: true in fleet.yaml (plus owner_bot and repos), then claudlobby config apply |
| `heavy-slot` | **off** — no deployment gate: a composed hook is live on every bot the next generate composes it for (#1310), with no restart in between, and this one rewrites the bot's heavy commands, so the manifest is the only place one bot can go first | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.heavy_slot: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.heavy_slot once it has run clean |
| `keepalive-limit-resume` | **off** — no deployment gate: claudlobby/_runtime_scripts/ is in force on every bot at publication, and this door types into a bot's pane, so one armed bot is the only canary | door | fleet.yaml env: → bot.conf | KEEPALIVE_LIMIT_RESUME_ENABLED=1 in fleet.yaml bots.NAME.env: (then claudlobby config apply; the bot reads it at its next start) |
| `manager-checkin` | **off** — model spend — a manager turn for each /checkin sent — and it injects into a live session | fleet job | fleet.yaml | defaults.jobs.manager-checkin.enroll: true in fleet.yaml, then claudlobby config apply |
| `mcp-package-probe` | **off** — reaches the NETWORK on a compose. Planning must stay offline and fast by default, and a registry outage must never be the reason a fleet cannot compose. The offline half of the check (is the package pinned?) is unconditional and needs no flag | composition | fleet .env | CLAUDLOBBY_MCP_PROBE_ENABLED=1 in the fleet-tier .env |
| `public-write-guard` | **off** — no deployment gate: a composed hook is live on every bot the next generate composes it for (#1310), with no restart in between, and this one refuses GitHub writes, so the manifest is the only place one bot can go first | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.public_write_guard: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.public_write_guard once it has run clean |
| `shared-config-isolation` | **off** — restricts access to shared host resources used by running bots; enable for one canary bot before widening the manifest default through Git update | composition | fleet.yaml bots.<bot> → published composition | bots.<bot>.isolation.shared_config: true in fleet.yaml on an independent canary root with ONE armed bot first, then that installation's own claudlobby --root CANARY_DATA config apply (Git update can restart enrolled bots; the deny then binds on the next tool call); widen to defaults.isolation.shared_config once it has run clean |
| `weekly-worker-restart` | **off** — bounces live worker sessions (context is the thing this system exists to keep) | fleet job | fleet.yaml | defaults.jobs.weekly-worker-restart.enroll: true in fleet.yaml, then claudlobby config apply |
| `worker-unassigned` | **off** — pages the manager about the assignment loop and has no rate guard beyond the debounce | door | fleet.yaml env: → bot.conf | OBSERVABILITY_UNASSIGNED_CHECK=1 in fleet.yaml bots.NAME.env: (then claudlobby config apply; the bot reads it at its next start) |
| `pane-send-chunking` | **on** | door | fleet.yaml env: → bot.conf | PANE_SEND_CHUNK_BYTES=0 in fleet.yaml bots.NAME.env: (then claudlobby config apply; the bot reads it at its next start) |
| `plane-recording` | **on** | door | fleet .env | PLANE_EMIT_DISABLED=1 in the fleet-tier .env — the ruled harness exemption; silences EVERY door at once |
| `registry-scan` | **on** | composition | fleet .env | none — first-fleet initialization refuses PLANE_EMIT_ENABLED=0 in the fleet-tier .env; an ordinary update with it leaves the recorded rows as they are |
| `session-export` | **on** | fleet job | fleet .env | SESSION_EXPORT_ENABLED=0 in the fleet-tier .env |
| `spindown-receipt` | **on** | door | fleet.yaml env: → bot.conf | SPINDOWN_RECEIPT_ENABLED=0 in fleet.yaml bots.NAME.env: (then claudlobby config apply; the bot reads it at its next start) |
| `task-recheck` | **on** | fleet job | fleet .env | TASK_RECHECK_ENABLED=0 in the fleet-tier .env |

<!-- END GENERATED: switches -->

**Which carrier — the `Carrier` column, and why it is a column.** The two carriers reach different places, so a switch has to name the one that actually reaches its door; a table that names the other is worse than no table, because you write the flag, watch nothing change, and conclude the door is broken.

- **`fleet.yaml` `env:`** (declared per bot under `bots.<name>.env`, not in `defaults:`) is composed into that bot's `bot.conf`, which the bot's session reads after the `.env` tiers, so it wins there. It is the carrier for a door running inside a bot's Claude session — the SessionEnd digest, a spin-down the bot runs itself. It reaches neither `generate` nor a timer.
- **The fleet-tier `.env`** is read by `generate`, and the composer carries the tier's **resolved value** onward to the places that cannot read it themselves: an `Environment=` line on the timer unit (a unit sources no `.env` at all) and, for the estate silencer, an export in `bot.conf`. A session gets the tiers' lines at each start as well, with or without `export`.

Under an on-by-default rule the stamp matters most for the `0`: an off switch that cannot reach the door is not an off switch. Only an exact `0` disarms; an empty assignment (`export FLAG=`) wins at its tier but is not a `0`, so the door stays on. A disarmed door no-ops **loudly** in its log — a silent skip reads exactly like a broken timer.

Host-scoped switches (`plane-daemon`, `plane-view`, `plane-owner`, `plane-prune`, `plane-expire`, `plane-host-probe`, `update-siblings`, `update-restart-notice`, `vault-sync`, `boot-capture`) are **not** reachable from `fleet.yaml` — host jobs bypass the fleet defaults merge. See [`system-yaml-schema.md`'s Defaults section](system-yaml-schema.md#defaults-the-rule).

### `fleet.manager` and `fleet.teams`

`manager` is required and names one existing local bot. It owns fleet intake,
routing and follow-up; changing this field transfers current responsibility.
Historical actor/assigner records remain unchanged. Missing or ambiguous ownership
is refused: existing manifests must explicitly name their manager before using
this release. A single-bot fleet names that bot.

Teams optionally group workers under that same manager. Each team's `manager`
must equal `fleet.manager`; reporting links cannot introduce another fleet owner.
The generated organization block always names the fleet manager.

The manager receives the `checkin` protocol default when this fleet has another
local bot, including workers without team membership. Cross-fleet reporting links
alone do not qualify a singleton fleet. `system_defaults.protocols: false` removes
all default protocols (including shared-documentation defaults) and their required
skills/grants unless explicitly equipped. The scheduled beat remains separately
opt-in through `defaults.jobs.manager-checkin.enroll: true`. With no local workers,
no beat unit composes and an armed job produces a validation warning.

### `fleet.sweep`

Opt-in rolling code-audit sweep. A fleet-level nightly timer runs a no-LLM selector (`claudlobby/_runtime_scripts/code-audit-sweep.sh`) that picks the **stalest** repo — by the timestamp of its most recent `auto-audit`-labelled GitHub issue — and dispatches an audit into the owner bot's session via `claudlobby/_runtime_scripts/bot-sweep-cron.sh`. The audit's filed issues become the next run's staleness signal, so GitHub is the only ledger (no local tracker, no drift). Presence of the block opts in; omit it and nothing is emitted.

```yaml
fleet:
  sweep:
    owner_bot: astrid              # bot whose session runs the audit (required)
    repos: [acme/api, acme/web]    # optional; defaults to owner_bot's scope.repos
    label: auto-audit              # staleness label (default: auto-audit)
    schedule: "*-*-* 03:00:00"     # systemd OnCalendar (default: nightly 03:00)
    audit_types: [tech-debt, security]  # rotated per run (default: [tech-debt])
    enabled: true                  # default true when the block is present
```

`audit_types` takes the types the `code-audit-sweep` skill runs: `tech-debt`, `security`, `docs` and `product-enhance`. The selector rotates the list by day of year and hands the skill one entry per run; for any other name the skill runs no audit and emits `audit_failed`. `claudlobby config validate` warns on each such name, under the category `audit-type`, and names a type only when it has one: the type that replaced a name the skill's table listed before it was renamed (`security-audit` is `security`, `docs-review` is `docs`), or else the closest type when one is close. `data-model`, an audit that runs only by hand, and its old name `data-model-audit` get that said instead. It is a warning and never an error, so a manifest that names one still loads.

After editing `fleet.sweep`, apply the change with `claudlobby config apply` from an operator shell and inspect it with `host update status` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). The update enrolls the declared timer on Linux or macOS. To turn the sweep off, set `enabled: false` or take the block out, and apply that: its timer is removed, also when somebody paused it by hand ([how](fleet-update-lifecycle.md#a-teams-timed-job-turned-off-or-on)). The owner bot needs the `code-audit-sweep` skill (add `code-audit-sweep` to its `skills:`). Audit events (`audit_selected`, `audit_dispatched`, `audit_completed`, …) land on the plane; read them with `claudlobby --json event list --bot <owner> --source audit` and follow `data.next_cursor` when present.

### `bots.<bot>.briefing`

Equippable scheduled briefing (#627). A bot turns briefings on in `fleet.yaml` alone: the `briefing` skill is linked for it (no `skills:` entry needed), and each **slot** becomes a composed per-(bot,slot) `OnCalendar` timer (`<service_prefix>.briefing-<bot>-<slot>`) whose `ExecStart` runs `claudlobby/_runtime_scripts/briefing-trigger.sh <fleet> <bot> <slot>` — a committed, never-swept trigger that delivers `/briefing <slot>` into the bot's own session through the slash-aware `claudlobby/_runtime_scripts/dispatch.sh`, so the skill actually fires (never hand-install a briefing cron). Presence of the block opts in; omit it and nothing is emitted for that bot.

```yaml
fleet:
  bots:
    kev:
      brief:                                # SessionStart boot brief (#904 M1 / #1102 R3) — default OFF
        on_start: true                      # STRICT bool (a typo string is a parse error, never an arming).
                                            # Composes a SessionStart hook (matchers: startup, compact) running
                                            # `claudlobby brief --bot <id> --boot`: own dispatch lines (open/
                                            # overdue/orphaned, <=3 + disclosed overflow) + an empty-state line
                                            # with provenance (never a bare zero) + the door line, and for a manager
                                            # the bots with a note to leave them alone, when there is one. Token-capped
                                            # ~250, fail-open one-liner on door failure, explicit 10s timeout.
                                            # Compose-time gate: generate REFUSES if the installed CLI lacks
                                            # `brief --boot` (composed settings outlive installs). Rollout is
                                            # operator-held: single-bot canary until cost numbers are ratified.
      briefing:
        slots:                              # slot name -> systemd OnCalendar (NOT 5-field cron)
          morning: "*-*-* 08:30:00"         # daily 08:30
          analytics: "Sun *-*-* 17:00:00"   # weekly, Sundays 17:00 (custom slot)
        sections:                           # optional per-slot section list
          morning: [overnight, calendar, overdue]
        sources: [github, gmail]            # optional data sources the /briefing skill reads
```

- **Slot names must be shell identifiers** (`[A-Za-z_][A-Za-z0-9_]*`) — they become the `BRIEFING_SECTIONS_<SLOT>` env-var suffix. A non-identifier name (`week-end`, `9am`) is a **hard parse error**.
- **Slot values are systemd `OnCalendar`**, the same dialect as `fleet.sweep.schedule` — not 5-field cron. A 5-field cron value (`30 8 * * *`) is a **hard parse error** (the chain has no cron-translation layer).
- Composed into the equipped bot's `bot.conf`: `BRIEFING_SLOTS` (space-separated slot names), `BRIEFING_SOURCES`, and one `BRIEFING_SECTIONS_<SLOT>` per slot that declares sections — **`<SLOT>` is upper-cased** (shell-var convention; the skill upper-cases the dispatched slot to read it). The `/briefing` skill falls back to sensible per-slot defaults when a var is unset, so equipping with zero personalization works.
- **Enrollment** is owned by the Git update's native step. The unit set includes each declared `<prefix>.briefing-*` timer; taking a slot out of the file turns its timer off at the next update ([how](fleet-update-lifecycle.md#a-teams-timed-job-turned-off-or-on)). The updater does not disable unrelated timers.
- The validator **warns** when a briefing-equipped bot has no `connectors` to read from (sections that read external data would be empty).

### `fleet.workstreams`

Bounds for the per-fleet workstream registry (materialized from the plane; there is no file) — the fleet's bounded portfolio of concurrent work across unrelated repos. Optional; the defaults apply when the block is omitted.

```yaml
fleet:
  workstreams:
    max_active: 12    # cap on concurrently active workstreams — `open` refuses past it (default: 12)
    lease_days: 14    # lease length in days before a workstream needs renewal (default: 14)
```

Both values emit into every bot's `bot.conf` (`WORKSTREAM_MAX_ACTIVE`, `WORKSTREAM_LEASE_DAYS`) and govern the `claudlobby workstream` operation's open/renew checks. Parsed by `config.py` (`_coerce_workstreams`); the validator errors on a non-positive or non-integer value and warns on an unknown key. See `advanced-patterns.md` for the workstream lifecycle.

### `bots.<name>.expertise`

**Required.** A list of area-of-expertise filenames from `library/expertise/`. The first file's H1 titles the bot; subsequent files' H1s are stripped and their bodies append below.

Available out of the box:
- `orchestration` — dispatch, decision frameworks, fleet health
- `software-engineering` — lifecycle, branch/PR, testing
- `code-review` — mutation testing, verdict-first comments
- `frontend-design` — visual audits, Tailwind, screenshots
- `customer-service` — drafting customer replies, refund decisions
- `business-operations` — order management, supplier coordination, daily summaries

Add new ones by dropping markdown files in `library/expertise/`. Combine: `expertise: [software-engineering, data-engineering]` produces a bot fluent in both.

### `bots.<name>.role`

What the bot does, in a word or a few: `role: reviewer`. One line of text, set per bot. It
signs the bot's GitHub posts, and is public wherever the bot posts. Without it the bot signs
as "manager" (the bot `fleet.manager` names) or "worker". Library text can name it as
`{{BOT_ROLE}}`: the `project-team` rules use it to tell each bot whether it is the engineer or
the reviewer, and `bot show` lists it for the lead. It changes no routing or permission.

**The gh wrapper.** Every bot gets a composed `tools/gh` wrapper, ahead of the system `gh`
on its PATH, and keeps the login it would have without it (an App bot mints its App's token
per call). What the bot sends with `gh` gets the mention rule: a title, a body, a comment
given to `close` or `reopen`, a merge or revert message, release notes, `gh api` fields, an
`--input` document and the strings of a GraphQL mutation (but a file's `path` and `contents`,
and outside the text fields a string with a `/` and no space, such as a branch),
read from the command, a file, standard input, `<(…)` or a FIFO. A source read once is not
read again: `gh` gets the text the wrapper read, changed or not, from a private copy; the
author's file is never changed. When the copy cannot be written (a full disk), `gh` reads a
file again, or gets a text from standard input or a pipe on its standard input from memory.
Two such texts, or a failure of the wrapper with no whole copy of one, send nothing: the
command fails and says why, since an empty text in its place would erase what a post holds. A
declared tool named `gh` or `github-signature.json` gives way to the composer's file, and
`config validate` warns about it (`tool-shadowed`). Since `tools/` comes first on the PATH, a
declared tool with the name of a program on the computer hides that program from the bot:
`config validate` warns with the same slug and names the program.

**The signature.** A pull request, issue, comment or review the bot writes with `gh`, with
`--body`, `--body-file` or the matching `gh api` endpoints, ends in:

```text
— Laura, reviewer
<!-- claudlobby:gp_3f9c... -->
```

The second line is hidden on GitHub. Its ID is random, and the Plane holds a record under it:
the bot, its open tasks, the repository, the kind of post, the time and the link `gh`
printed (`gh pr review` prints none; the hidden ID finds that review), never the text. With the same digits, `claudlobby --fleet <fleet> event show ev_3f9c...` reads it. An
edit keeps the first author's signature, and the record says who made the edit. It is a label,
not cryptographic proof: anyone can type one. The wrapper never stops a post. What it cannot
read goes out as `gh` was given it (an editor, a saved draft, an `--input` that is not JSON)
and what it cannot sign goes out unsigned (`gh pr create --fill` without `--body`,
`--edit-last`, a body too long to sign); either is one line for the bot, and
`github_post_sent` carries the reason (`script_error` for a bug). The one exception is the
text that can no longer reach `gh` whole, above. For a bot with
`public_write_guard`, a signature line that holds a word of the host's list, or a list that is
there and cannot be read, leaves the post unsigned; no list, or an empty one, does not. Not
signed: posts made with the GitHub server's tools, comments given to `close` or `reopen`,
merge and revert messages, GraphQL mutations and releases.

### `bots.<name>.voice`

Optional path to a voice overlay (relative to repo root). Voice content gets injected after the persona's H1 but before the rest of the body. Goal: expertise = capability, voice = personality.

### `bots.<name>.mission`

One-paragraph charter — why this bot exists, what success looks like. Forces every bot to articulate its purpose in `fleet.yaml` itself (kept visible alongside the rest of the config). Composed into a `## Mission` section.

### `bots.<name>.reports_to` / `bots.<name>.manages`

Optional organizational reporting metadata, including cross-fleet relationships.
The generated organization section labels these separately from `fleet.manager`.
They do not grant fleet task ownership, change worker report routing, or promote
another bot to manager. Check-in defaults follow the explicit fleet manager and
presence of local workers, as described above.

### `bots.<name>.scope`

Operational boundary. Composed into a `## Scope` section. Common fields:

- `org` — GitHub org the bot operates within
- `repos` — list of repos the bot owns/touches
- `snowflake_targets` — dev/prod/etc the bot may use

Any extra fields are passed through verbatim.

`scope.org` is the bot's primary work boundary, **not** a credential binding — a bot may push to
an org it does not "scope" to (its product org plus the framework repo it contributes back to).
Credentials are declared separately, below.

### `fleet.defaults.credential_sources` / `bots.<name>.credential_sources`

```yaml
fleet:
  defaults:
    credential_sources:
      GITHUB_PAT: cli:gh-token      # this fleet takes the host CLI identity
  bots:
    ravi:
      credential_sources:
        GITHUB_PAT: literal          # ...except ravi, which uses its own .env value
```

Maps an env var **name** to where its value comes from, overriding the default the
library contract declares. Fleet-then-bot merged, bot winning — the same merge
`git_credentials` uses.

Values are members of a **closed, framework-owned registry**
(`known_values.KNOWN_CREDENTIAL_SOURCES`: `literal`, `cli:gh-token`, and
`mint:github-app` reserved). An unregistered value is a `validate` **error**, held to
exactly the same rule as a contract's own `source`: the resolver dispatches on the
whole identifier through a fixed `case` arm, so a value arriving from `fleet.yaml`
must be no more admissible than one arriving from a library fragment. A second,
laxer door into the same resolver would void the injection guarantee for both.

**This is schema only today.** Nothing resolves these yet — declaring one records
intent and appears in the credential register; it does not fetch anything. Supply
the value in a `.env` tier as usual. `mint:github-app` additionally warns, because
it is registered and deliberately unresolvable.

Why per-scope rather than one contract-wide answer: a var is resolvable at **any**
`.env` tier, so "where does this value come from" is a question each scope can answer
differently — a fleet equipping its own GitHub App, a single bot declining automatic
resolution.

### `fleet.defaults.git_credentials` / `bots.<name>.git_credentials`

The bot's `github` line can name one login for `gh` and `git` alike instead: see [The GitHub login of a bot](#the-github-login-of-a-bot). This setting is about `git` alone, and works as before for a bot whose line names no login.

Maps a **GitHub org** to the **name of the env var** holding that org's token. Declarable
fleet-wide under `defaults:` and overridable per bot; the two are merged per-org (a bot adds an
org without restating the fleet's).

```yaml
fleet:
  defaults:
    git_credentials:
      OrgA: ORGA_GITHUB_PAT       # org -> env var NAME, never a token
  bots:
    somebot:
      git_credentials:
        OrgB: ORGB_GITHUB_PAT     # merges with the fleet default, per-org
```

**Why this exists.** GitHub fine-grained PATs are **single-resource-owner**: one token cannot
carry write access to two orgs. A host whose bots contribute to more than one org therefore needs
one token per org — and a single git credential helper cannot serve both. Worse, `gh auth
setup-git` installs a helper for `https://github.com` that answers first for *every* org, so a
push to the second org presents the first org's token and fails with a `403` that reads like a
permissions problem and is not one.

**What it composes.** A `<bot_dir>/.gitconfig` that routes per org, plus
`GIT_CONFIG_GLOBAL` in `bot.conf` pointing at it. That file `include`s the operator's
`~/.gitconfig` first, so `user.name` / `user.email` are preserved (per the
`git-identity-no-overrides` guardrail) — it extends global config rather than replacing it. Orgs
you do not declare keep the host default helper.

**Values are never composed.** The generated helper references `$YOUR_VAR`; git reads the value
from the process env at push time, so the composed file carries no secret. See the env-name
contract in [`environment-variables.md`](environment-variables.md).

### `fleet.defaults.github_app` / `bots.<name>.github_app`

A bot whose `github` line names its login ([The GitHub login of a bot](#the-github-login-of-a-bot)) reads only `slug` and `bot_user_id` here, for its commits as the App and for the issues that the App filed. `orgs:` can't stand beside such a line. What follows is about a bot without one, except **Issues that the App filed**, which is about both.

GitHub App git-auth routing (App-auth P3, epic #1270 — dormant by default; declaring nothing
composes nothing, byte-identical to before the feature existed). Declarable fleet-wide and
overridable per bot; the merge is per-field, and a bot may opt out of a fleet default with
`enabled: false`.

```yaml
fleet:
  defaults:
    github_app:
      slug: my-fleet-app          # App URL slug — its issues count as the team's; with bot_user_id, commits carry the App's email
      bot_user_id: 1234567        # the App BOT USER id (not the App id); connector link github --existing says it
      # orgs: [MyOrg]             # optional: route only these orgs via the App
```

**What it composes.** An App section in the per-bot `.gitconfig` (`GIT_CONFIG_GLOBAL`): the
`claudlobby/_runtime_scripts/git-credential-github-app` helper by absolute path, with nothing that stores its tokens (each git connection mints its own), the
ssh→https `insteadOf` rewrite (App tokens are HTTPS-only), the App commit identity when
both identity fields are set, and per-call minting in the bot's `tools/gh` wrapper (on PATH
ahead of system `gh`), so a `gh` call uses the App without anyone remembering to.

**The App commit identity** is the bot's name with the App's noreply email
(`<bot_user_id>+<slug>[bot]@users.noreply.github.com`). GitHub attributes the commit to the App
by its email, and `git log` says which bot made it.

**Issues that the App filed** count as the team's own work, so one bot can file an issue that another
takes. With `slug` set, the composer writes `ISSUE_INTAKE_TEAM_APP` for the bot, whatever the bot
signs in with, and the issue intake trusts that App beside the accounts in
`ISSUE_INTAKE_TRUSTED_AUTHORS`. Any other App's issues count only when a person lists it there.

**Commit identity is PER-ORG when `orgs:` is scoped** (#1300). With `orgs:` declared, the
App identity applies only in repos whose **remote** is one of those orgs (via a
`includeIf "hasconfig:remote.*.url:…"` pulling in a sibling `.gitconfig-github-app-id` fragment,
git ≥ 2.36); every other repo keeps the operator identity from the include. So a bot that
commits to *both* the App's org and other orgs carries the App's email on the App's repos and
authors as the operator elsewhere — and the App never needs access to those other orgs (their pushes use
the host default helper). A host-generic App (no `orgs:`) sets the identity globally instead.
The match is on the raw remote URL across all three spellings (https, `git@github.com:`,
`ssh://`) and is **case-sensitive** on the org segment — a remote cloned with non-canonical
casing (`orga` for a declared `OrgA`) authors as the operator, same as the `insteadOf` rewrite. Credential VALUES ride `GITHUB_APP_ID` /
`GITHUB_APP_INSTALLATION_ID` / `GITHUB_APP_PRIVATE_KEY_PATH` in the fleet `.env`. Nothing stores
an App token, so bot-tier values apply to that bot alone; set all three, because a missing one is
read from the host's config file.

**Precedence is per-DECLARATION, by section order.** An org with an explicit `git_credentials`
PAT wins over the App for that org — even when the PAT var is EMPTY (the org helper answers with
an empty password, git presents it, GitHub 401s; the App helper is never consulted). The gh
fallback survives only for org-scoped App declarations; a host-generic App suppresses it, because
its only remaining role would be silently substituting the operator identity after an App-helper
failure.

**Restart-not-reload applies** — the composed `.gitconfig`, `bot.conf` exports, and `tools/gh`
reach a running bot only at its next restart.

Keys must be org names — a key containing `/` is rejected, because repo-scoped routing would
silently never match. A declared var that is unset in every `.env` tier is a `validate` **warning**
(not an error): a missing token is an operator gap, and generation still succeeds.

Full root cause and the open design forks:
[`plans/archive/2026-07-27-per-org-git-credential-routing.md`](plans/archive/2026-07-27-per-org-git-credential-routing.md).

### `bots.<name>.model_strategy`

Escalation rules. When you have a bot that runs Sonnet for routine work but should escalate to Opus for architecturally tricky tasks, declare it here. Composed into a `## Model Strategy` section so the bot is aware of its own escalation pattern. Emitted as `MODEL_STRATEGY_*` env vars in `bot.conf` for skills/protocols to read.

Subagent model preferences (`explore`, `plan`, `general`) control which model subagents use. These are stored in the `raw` dict and emitted as env vars (e.g., `MODEL_STRATEGY_EXPLORE=haiku`).

### `bots.<name>.skills`

List of skill basenames from `library/skills/`. Generator symlinks each into `runtime/bots/<name>/.claude/skills/`. Bot accumulates `defaults.skills` + bot-level (deduped, in order).

### `bots.<name>.connectors`

The services the bot works with, by their folder in [`library/connectors/`](../library/connectors/README.md). A connector gives the bot what the service has: its MCP server, merged into `.mcp.json`; its guide, in `CLAUDE.md`; and the keys and permissions both need.

```yaml
connectors:
  - posthog                               # the server and the guide
  - vercel                                # a guide alone: the bot uses the CLI
  - gws: {instances: [personal, work]}    # one server for each account, and the guide
  - notion: {server: false}               # the guide without the server
```

A bot has the team's connectors (`defaults.connectors`) and its own. When both name a service, the bot has its server if one of the two lines gives it, with the `instances:` of the team's line when that one does. `config validate` names a line that another one overrules (`connector-overruled`): accounts that the bot doesn't get, or `server: false` for a service whose server the bot gets from the team all the same. It also names a plain `github` beside a line that says `guide: false`. The order of a list means nothing. An entry that can't be read is refused, with its place in the list. When a service has a guide, its server never comes without it.

**Several accounts of one service.** Each name in `instances:` gives one server in `.mcp.json`. For `notion: {instances: [default, work]}` they are `notion` and `notion-work`. Each has keys of its own: `default` keeps the service's prefix (`NOTION_TOKEN`), and `work` has `NOTION_WORK_` (`NOTION_WORK_TOKEN`). Set each in `.env`. The [Notion guide](integrations/notion-integration.md) shows a whole example.

#### The GitHub login of a bot

The `github` line can name the login that the bot's `gh` and `git` both use, and another one for some owners of repositories. Write one of these:

```yaml
connectors:
  - github: {login: computer}             # this computer's own sign-in
  - github: {login: app}                  # the team's GitHub App
  - github: {login: {key: ACME_TOKEN}}    # one saved key, by its name
  - github: {login: app, guide: false}    # the login without the guide
  - github:                               # one login, and others for some owners
      login: computer
      owners: {OneOrg: app, OtherOrg: {key: OTHER_TOKEN}}
```

- **Only that login counts.** When it fails, `gh` and `git` stop there: no other login takes its place. A `GH_TOKEN` or `GITHUB_TOKEN` that is saved for the bot is not used, unless the line names it. Only an address that stays SSH goes past it, see below.
- **The team's line and the bot's.** A bot's line that names a login takes the place of the team's, whole. So write in it every owner who has another login. `- github` alone keeps the team's line. `login:` is needed in every such line: without it, nobody chose the login for the other owners. [An update writes a line into the bot's own list](fleet-update-lifecycle.md#the-github-login-of-each-bot). A bot that has one gets nothing from a `github` line or a GitHub server under `defaults:`, so change it at the bot.
- **A command can bring a token itself,** as in `GH_TOKEN=$OTHER_KEY gh pr list`. That call then signs in with this token, and every other one with the line's login. When GitHub refuses the token the call fails, and the line's login isn't tried. A token in a Claude settings file counts for every `gh` command in the same way, so keep none there. For `git` a token counts that stands in the address. A `GH_TOKEN` before a `git` command counts only with `login: computer` and no other owners, where `gh` signs `git` in, and when the line's own key has that name. There are two exceptions, for a line whose own key is called `GH_TOKEN` or `GITHUB_TOKEN`. A token that a command brings by the name of that key can't be told from the bot's own, so an owner with another login keeps that login, in `gh` and in `git`. And `gh` takes a `GH_TOKEN` before a `GITHUB_TOKEN`, so where the own key is called `GH_TOKEN`, a `GITHUB_TOKEN` that a command brings doesn't count.
- **Which owner counts.** For `git` it is the owner in the address. For `gh` it is the owner that the call names, or that of the repository it runs in. A call about an account or a gist, or a search that names no owner, has the usual login. An owner inside a search text (`repo:OneOrg/site`) isn't seen, so add `--owner`. A command of your own (`gh alias`) counts as one about the repository it runs in. Capitals and small letters make no difference, as on GitHub. `git` refuses an address such as `Any/../OneOrg/site`, which hides whose repository it is about. A `gh api` call that names a repository by its number has the usual login, and one to GraphQL has that of its `owner` field, without one that of its `login` field, or else that of the repository it runs in. A search in the repositories of several owners doesn't run, nor does a query with several such fields that differ: make a call for each owner. A command that works on two repositories, such as `gh issue transfer`, still has one login.
- **The App** keeps its facts where they are: `slug` and `bot_user_id` in `github_app:`, and the three `GITHUB_APP_*` values in `.env`. `claudlobby --fleet TEAM connector link github --existing` saves the three and says the other two ([GitHub App setup](runbooks/github-app-setup.md#step-3--link-the-app-to-a-team)). When a bot lacks one of the three, that one is named and the call stops: none is taken from the App that `host github-app setup` saved for this computer. With both facts, commits have the App's email: every commit when `login: app` makes it the usual login, also for an owner with another login, and else those in the repositories of its owners.
- **A key** is saved with `claudlobby --fleet TEAM connector keys set NAME`. The one of a single owner can't be called `GH_TOKEN` or `GITHUB_TOKEN`, which `gh` would use for every owner.
- **SSH.** With `login: computer` and no other owners, `git` works as you have set it up on this computer, SSH included. An App or a key works over HTTPS alone. So with any other line, `git` reaches GitHub over HTTPS for every owner, and this computer's sign-in is then the one of `gh`. That holds for these SSH addresses too: `git@github.com:…`, `github.com:…`, `ssh://git@github.com/…`, `ssh://github.com/…`, `ssh://git@github.com:22/…`, the same five of `gist.github.com`, and an `ssh://` one with the user `git` at GitHub's other host, `ssh.github.com`, with port 443 or none. Any other stays SSH and signs in with your SSH key, such as one with a host name from your SSH settings (`git@github-work:OneOrg/site`), with capitals in the host's name, or with a short name that you gave GitHub in your git settings (`gh:OneOrg/site`). So does an HTTPS address that a git setting turns into SSH, when that setting is for one owner or repository, or stands in the system-wide settings and is for all of GitHub: `config validate` names such a setting.
- **No GitHub server.** The bot gets the guide of `github` and not its MCP server, which would post with a login of its own. With `guide: false` it goes without the guide too. Only a line that names a login can say that.
- **One place.** `git_credentials:`, `orgs:` of `github_app:` and the connector `github-app` name a login too. Beside such a line they are refused, also from `defaults:`, and the message says which.

`connector keys list` shows the login of every bot. A change reaches a running bot at its next restart. One limit: with `login: computer` and no other owners, `git` still takes a `GH_TOKEN` that stands in a Claude settings file, so keep none there.

**A fleet's own files.** A server or a guide of the fleet's own (`library/mcp/<name>.json`, `library/integrations/<name>.md` in its overlay) is listed by its name in the same way, and replaces the shipped half of that name. A guide in a folder is `dir/name`, and `dir/` stands for every guide in that folder.

**What a connector brings along.** A guide can bring skills and protocols, through `requires:` in its `connector.yaml`. The bot composes with them as if it had declared them, and loses them when the connector goes, unless it declares them itself.

**The two older lists.** Before `connectors:` there were two: `mcp:` for a service with its server and its guide, and `integrations:` for a guide alone. A file that has them works as before: `mcp: [notion]` is `connectors: [notion]`, and `integrations: [notion]` is `- notion: {server: false}`. One bot, or `defaults:`, has either the one list or the older two: with both, the file is refused and the message says which key to move. An older list with nothing in it, such as `mcp: []`, may stay. An update [puts the one list into the file](fleet-update-lifecycle.md#one-list-of-connectors), by itself when nothing changes for a bot. A version of Claudlobby from before `connectors:` passes over that list, so don't copy such a file to a computer with one.

### `bots.<name>.heavy_slot` / `fleet.defaults.heavy_slot`

Opt-in, off by default (#1686). Heavy jobs stacked across fleets have stormed the primary host: load 25 to 57, iowait up to 66%, swap full. With `heavy_slot: true`, the bot's heavy Bash commands take a host-wide slot, and a call made while every slot is taken is refused before it runs. The refusal names the holder, so the bot retries later instead of hanging behind someone else's suite.

```yaml
bots:
  ravi:
    heavy_slot: true   # STRICT bool: a typo string is a parse error, never an arming
```

- **What counts as heavy:** a whole pytest or vitest run (a run that names its test files is not gated), a pip/uv/npm/pnpm/yarn install, a `test` or `build` package script, `next build`, Playwright, and Chromium. They are recognised through `npx`, `pnpm exec`/`dlx`, `yarn`, `timeout`, `env`, `nice`, `nohup`, `flock`, `xargs`, `uv run` and `bash -c '…'`. `--collect-only` pytest calls do not take a slot. Bash tool calls only: a heavy job started from inside a script is not seen.
- **What the slot also runs when asked** (#2043): a type check or a lint, for example `heavy-slot.py run -- npx tsc --noEmit`. These are `tsc`, `vue-tsc`, `eslint`, `next lint`, and a package script named `lint`, `typecheck`, `type-check` or `check-types`, alone or with `:` and more after it. The hook leaves them alone: without `heavy-slot.py run` they start at once and take no slot. A watcher, a question about version or help, and `tsc --init` are refused; run those directly.
- **How:** configuration staging composes a PreToolUse hook, `claudlobby/_runtime_scripts/heavy-slot-guard.sh`, for this bot and for no other. It puts `claudlobby/_runtime_scripts/heavy-slot.py run --` in front of each heavy command and leaves every other byte of the command alone.
- **The slot** is a `flock` on `$CLAUDLOBBY_ROOT/state/heavy-slot/slot-N.lock`, whose contents name the holder: fleet, bot, the job's shape (its tool and flag names, never an argument value), start and, once it ends, release and exit code. A refusal names each holder's bot, tool and start time and, for a plain run with a time limit, when it is stopped at the latest, never its command. The kernel drops the lock when its holder dies, so a dead holder never wedges the slot. The next holder records the unreleased hold on the plane (`heavy_slot_unreleased`); a different boot id means the job was running when the host reset (#1644).
- **The queue** (#2124): a call that cannot take a slot, because every slot is held or a free one is another caller's turn, takes a ticket kept under its fleet and bot, and is refused with exit 75 as before; the same bot's next call finds the ticket. A free slot goes only to the head of the queue: the oldest ticket from a fleet other than the one that took a slot last, else the oldest. A waiter keeps its place by calling again. Nothing expires while every slot is held; once a slot is free, a ticket whose holder has been silent for 180 s is dropped (`heavy_slot_ticket_dropped`). A refusal and the take its ticket waited for carry the ticket's number.

- **Knobs, host-wide, read on every use:** `state/heavy-slot/slots` holds the slot count (1 when absent). `state/heavy-slot/disabled`, when it exists, makes the hook pass every call through at once, with no generate and no restart. `state/heavy-slot/no-queue`, when it exists, makes every caller decide on the slots alone, as before the queue. `state/heavy-slot/run-lines` and `state/heavy-slot/render-lines`, when they exist, hold the host's own lines and their bounds (below); with no file, the lines and bounds are this host's numbers, held in the code until a design sizes them from each host's own spec. `claudlobby/_runtime_scripts/heavy-slot.py status` answers who holds each slot, or who held it last, and who waits in the queue.
- **A host hold** (#2160): the operator stops new heavy runs on this computer for a while with `claudlobby host hold set --reason TEXT --by NAME [--minutes N]`, and ends it early with `claudlobby host hold lift --by NAME`. Both refuse a bot session. It holds whoever asks the slot: a bot with `heavy_slot: true`, and any `heavy-slot.py run`. While it stands, the hook refuses what it gates and also the test and build runs it lets through (a run that names its test files, a watcher), and `run` refuses at exit 75, both with one sentence that names only when the hold ends. What goes on as before: a run under way, other commands (a tool asked for its version or help among them), a type check or a lint that is not started with `run`, a bot without the slot that does not call `run`, tools the slot does not know, a command it cannot parse, and a `sudo` run. With `disabled` present the hook is off, so only an explicit `run` is held. The file is `state/heavy-slot/hold`, JSON with `reason`, `set_by`, `set_at` and `until` (UTC, `2026-01-05T08:00:00Z`). A hold ends by itself: after 60 minutes unless named, at most 1440. A hold file that does not read (empty, not this JSON, a folder, a link) holds until 60 minutes after the file's own time. A time more than 5 minutes ahead of the computer's clock does not stand until the clock reaches it. `heavy-slot.py status` names the hold, and in your own shell also the reason and who set it. Deleting the file ends it at once.
- **A render** (#2221): a bot runs a headless browser render as `claudlobby/_runtime_scripts/heavy-slot.py run --profile render -- COMMAND`, opted in or not; plain `run` refuses a script (#2039). A render reaches only its page's own origin: its scheme, host and port. COMMAND runs a Chromium-family browser, behind `timeout`, `env`, `nice` and the like, with one page among its arguments, and the runner composes its command line: it adds the switches that turn the browser's background networking off (component updates, Safe Browsing, metrics, sync, field trials, extensions, Translate, the media router, the network time fetch, AI Mode's eligibility check, the preconnect to the search engine and sign-in to the browser), whatever COMMAND passed, and points every connection the browser makes at a proxy the runner starts for the run and ends with it, which admits the page's origin and refuses every other, another port on the page's own host included. `--allow-host ORIGIN`, before the `--`, admits one more origin, for that run only: `https://HOST[:PORT]` or `http://HOST[:PORT]` admits that origin alone, and a bare host its two default origins, `https://HOST:443` and `http://HOST:80` (the runner says so on stderr). A page whose look depends on another origin (fonts, images, a CDN) renders without it unless that is the one allowed origin: a render takes one `--allow-host`, and the runner refuses a second. So a check whose page needs more than one asset origin is not a faithful picture, and the bot should say so in its result. The record and the `heavy_slot_released` row name each origin the proxy refused (`refused`, each with its count), so a check can see what its page could not load. A render's record can name the browser's own account-list request (`tunnel accounts.google.com:443`) as refused. A file, data: or about:blank page reaches no host, and so does a browser run with no page (a version read): neither gets a proxy. A run whose page it cannot tell is refused at exit 80 with nothing started: two pages, a word that is not a full URL, or a host it cannot name exactly. So is a page render on a host where a managed browser policy is set, and one whose proxy is not ready within 5 s of the slot's take, which lets the slot go. A browser that plain `run` runs, which is where the hook sends a browser command, is kept to its page the same way, on Linux; on any other host a plain `run` refuses a browser at exit 80, naming it, with nothing started, as a render is refused there. A script can declare a page and use the managed browser described below. A legacy script reports `reach: open` while the host permits it. The runner reads the host itself before it asks for the slot, and the render starts only while MemAvailable is at or above 4820 MiB, the 1-minute load is under 16 and no stop line is crossed; otherwise it exits 75 with nothing started. With the slot taken through the queue, the render runs in a systemd user scope of its own with its session bus cut, and the runner kills the whole scope when MemAvailable falls under 3800 MiB, the 5-minute load passes 25, the 1-minute load passes 40 or the render passes 45 minutes: it exits 79 and records `heavy_slot_stopped`. It stops a render the same way when its proxy ends early (line `proxy`), and when the browser's own command line, read word by word or as the one string of a rewritten process title, does not carry the proxy, the loopback rule and the host map the runner composed, or the job ends before that line could be read (line `reach`, the reading naming the job's own exit); an empty `--load-extension=` or `--disable-extensions-except=` does not stop it. A runner killed outright still takes its render with it. After a kill, no render starts for 30 minutes (exit 75); a stop on line `proxy` or `reach` is not a kill to this rule. After two kills in one local day, renders are on hold (exit 80) until the fleet's manager, or the operator, runs `claudlobby/_runtime_scripts/heavy-slot.py lift-hold --by NAME [--reason TEXT]`, which records who lifted it; time passing never lifts a hold. The kills and lifts are kept in `state/heavy-slot/render-record`. Exit 80 means the render cannot run here: no systemd user scope, a lines file or render record it cannot read, or a hold. `state/heavy-slot/render-lines` sets the numbers, one `name = value` per line (`start_mib`, `start_load1`, `stop_mib`, `stop_load5`, `stop_load1`, `poll_s`, `max_minutes`), and the two bounds a render shares with a plain run (#2790): `stop_mib` at or over `stop_mib_floor` (3000), and `poll_s`, a render's notice, at most `notice_within_s` (6). A file whose numbers break its bounds refuses every render at exit 80. A render has no off. Linux only.
- **What a render's processes may gain:** the render scope's keeper first sets the kernel's no_new_privs flag on itself, so nothing the render runs, COMMAND included, gains privileges through a setuid or setgid program or a file's capabilities: such a program runs with the render's own privileges. A keeper that cannot set the flag starts nothing, and the render ends at exit 80, not started.
- **A run's stop line and time limit** (#2221, #2043): every plain `heavy-slot.py run` is watched, on by default at `stop_mib` 3800 MiB (`debounce_reads` 2, `poll_s` 2, `grace_s` 10) and `max_minutes` 150; `state/heavy-slot/run-lines` (`name = value`) sets the host's own values and bounds, and its one off, the line `stop = off` (#2790). A run runs its job in a session of its own and reads the host's free memory every `poll_s`: MemAvailable where there is a meminfo, else `vm_stat` (free, inactive and speculative pages, the figure `avail_ram_mb` gives on macOS). Once `debounce_reads` readings in a row are under `stop_mib` it sends SIGTERM to the job's process group and to every process found, by parent link, to have left it, SIGKILL after `grace_s`, releases the slot and exits 79 with a `heavy_slot_stopped` row. A failed reading never stops the job. A job still running `max_minutes` after its own start is stopped the same way (line `max_minutes`), also where the readings fail; the wait in the queue does not count. The bounds are host config in the same file: `stop_mib` at or over `stop_mib_floor` (3000 MiB here), a crossing noticed within `notice_within_s` (`debounce_reads` x `poll_s`; 6 s here), and SIGKILL due within `stopped_within_s` (that notice plus `grace_s`; 21 s here). `max_minutes` takes any positive number up to 1440, a day. A file it cannot read, or whose values break its bounds, refuses every plain heavy run at exit 80, and `status` names it; no number turns the stop off, and `stop = on` or any word but `off` is refused. With `stop = off` nothing stops a run, neither the memory nor the time: it says so on stderr and in `heavy_slot_acquired` every time, and is still read (#1645).
- **A refusal starts nothing, whatever becomes of its exit status.** `heavy-slot.py run` exits with the job's own code when the job ran, 75 when nothing started and a later try can run it, 79 when the wrapper stopped its job, 80 when the run was refused or a render could not start its job (#3280), and, once a plain run has taken the slot, 127 when its command is not found and 126 when it cannot be executed for any other reason, its release recorded either way; a direct browser or legacy script render gives 127 for a missing command, 126 for a permission error and 80 for another failure to execute it. A managed script render gives 80 if setup prevents the script from starting. Without `set -o pipefail`, `heavy-slot.py run … | tail` exits with tail's status, so a script must not read success from it. The render itself never depends on that status: the runner reads the start line in the process that would start the render, and prints its refusal on stderr as its last line.
- **It only counts bots that opted in.** A heavy job run by a bot without the key takes no slot and is refused by none, unless that bot runs it through `heavy-slot.py run` itself, as a render does.

To arm one canary bot, set the key in the manifest of an independent native canary (its own installation, data root and labels), then apply it there with that installation's own `claudlobby --root CANARY_DATA config apply` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). An update is whole-installation; do not use a production manifest to simulate a one-bot canary. Hooks are read on demand once delivered, so the publication boundary is essential. The earlier hook mechanism was measured with a headless session on Claude 2.1.281; that is not proof of the current update path. To widen it, set `defaults.heavy_slot: true`. A bot's own `false` still opts that bot out.

#### Managed script renders

Run the script from its project directory. Declare the page before the command separator. For example, a Python script that renders a local HTML file can run as follows.

```sh
heavy-slot.py run --profile render --page "file://$PWD/page.html" -- python3 render.py
```

The runner starts headless Chromium on a blank page. The script receives the declared URL in `HEAVY_SLOT_PAGE` and a private WebSocket endpoint in `HEAVY_SLOT_CDP_ENDPOINT`. It must connect within 60 seconds of starting. A script that exits before connecting also fails. The script and its children share a loopback-only network with Chromium. Only the managed browser can use the runner's origin-filtering proxy. HTTP requests use the declared HTTP origin. TLS tunnels, including secure WebSockets, require a declared HTTPS origin. The proxy waits for the managed browser to begin its TLS handshake before connecting upstream. Plain WebSockets that require a CONNECT tunnel are refused. A file, data URL or `about:blank` needs no proxy. The direct-browser form still takes its page in Chromium's arguments.

A Python Playwright script can navigate the managed browser and write its output in the project directory.

```python
import os
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    browser = playwright.chromium.connect_over_cdp(os.environ["HEAVY_SLOT_CDP_ENDPOINT"])
    page = browser.contexts[0].new_page()
    page.goto(os.environ["HEAVY_SLOT_PAGE"])
    page.screenshot(path="page.png")
```

In Node, use `chromium.connectOverCDP(process.env.HEAVY_SLOT_CDP_ENDPOINT)` with Playwright or `puppeteer.connect({browserWSEndpoint: process.env.HEAVY_SLOT_CDP_ENDPOINT})` with Puppeteer. Playwright Test needs a fixture that connects over CDP. Its built-in `connectOptions` takes a Playwright protocol endpoint.

The host needs a systemd user session, Chromium at `/usr/bin/chromium`, system Python 3, bubblewrap, libseccomp (`libseccomp.so.2`), Landlock TCP rules (ABI 4 or later) and permission to create user and network namespaces. Install bubblewrap with `sudo apt install bubblewrap`. Ubuntu 24.04 restricts unprivileged user namespaces by default, so an installed `bwrap` can still be refused ("setting up uid map: Permission denied"); an administrator must allow it for bwrap, either with an AppArmor profile that grants `userns` to `/usr/bin/bwrap` or with the `kernel.apparmor_restrict_unprivileged_userns` sysctl, which affects the whole machine, and the render stops with a message saying so. Chromium must also be able to start its own sandbox inside that namespace with the kernel’s no-new-privileges flag set. The script gets a private home and temporary directory, system executables and a writable project directory. Install client dependencies in that project or the system runtime. Setup failure releases the slot with exit 80. A started script that misses the CDP connection ends on the `reach` line with exit 79.

Before requiring a page on an existing installation, inventory the scripts that use the render profile, migrate each to the managed endpoint and run it with a representative page. The `heavy_slot_acquired` events identify legacy runs by `reach: open`. Their command shape omits arguments, so counting distinct scripts also requires checking the owning project or job definitions. After migration, create `state/heavy-slot/require-script-page` under the installation's data root to refuse undeclared script renders before a slot or queue ticket is taken. Removing that file permits legacy script renders again. Explicit `--page` runs always use the managed browser.

### `bots.<name>.public_write_guard` / `fleet.defaults.public_write_guard`

Opt-in, off by default. A PreToolUse guard that refuses a GitHub-bound write when it would put a term from the host's list into a **public** repository. A private or internal repository is untouched: the terms are allowed there.

```yaml
bots:
  scout:
    public_write_guard: true   # STRICT bool: a typo string is a parse error, never an arming
```

- **The list is host configuration, never repository content.** It lives in `~/.config/claudlobby/public-write-terms`, a UTF-8 text file: one case-insensitive regular expression per line, with `#` comment lines (a byte-order mark at the start of the file is skipped). A file that is not UTF-8 text is a broken list (below). No term goes in a repository, test, issue, PR, commit or doc.
- **What it reads is what the write puts in the repository:**
  - an `mcp__github__*` tool that is not a read (`get_`, `list_`, `search_`): every string in its input except `owner` and `repo`;
  - a `gh` command in the issue, pr, release, gist, repo or label group that is not a read (`view`, `list`, `status`, `diff`, `checks`, `checkout`, `download`, `clone`, `browse`): its own words, the files it names as a body, and its standard input. `gh api` counts when it sends fields, unless it is a GET or a GraphQL query;
  - `git commit`: its messages, the lines and new paths it adds, and the new files an earlier `git add` in the same command names;
  - `git push`: the messages, added lines and new paths of every commit it would send, and of any commit made earlier in the same command, which does not exist yet when the guard runs. For git this is the complete check, since a commit publishes nothing until it is pushed.

  It reads the command as the shell does: a backslash-newline continues the line, a GitHub issue or PR URL names the target, `env NAME=value` and `NAME=value` set what the command sees, and the commands inside a command substitution are read. It does not read a directory named by `cd`, a body file's path, or the target repository's name, so a clean write made from a path that contains a term passes. It does not read removed lines either, so a commit that takes a term out passes.
- **Public means public at write time.** Only a hit asks where the write goes, so a write with no hit makes no call. The repository's visibility is read live (`gh api repos/OWNER/REPO`) and cached for 10 minutes in `state/public-write-guard/visibility.json`, so a repository made public is seen as public within 10 minutes. A REST call that fails fast is asked again over GraphQL (`gh repo view`), since a REST throttle leaves GraphQL working; when both fail, an answer cached up to a day ago stands in. An unknown answer is never cached, and a cache stamp from the future is not trusted.
- **It refuses with a reason and never rewrites.** The reason names the repository, its visibility and which part matched (the command, a body file, the staged changes, the commits to push), never the matched text. Its events name the bot, so `claudlobby event list --bot <bot> --type public_write_refused` and the bot's brief see them.
- **Failure directions**, each chosen on purpose:

  | case | what happens |
  |---|---|
  | no list: no list file, or one with only comments and blank lines | allow, and a critical `public_write_guard_unarmed` event in `claudlobby event list` (it does not page) |
  | a broken list, whatever stops it loading: a list path that cannot be read as a file (a directory, a named pipe or a device, for example), a file that is not UTF-8 text, a line that does not compile (too large a repeat count or groups nested too deep among them), lines that do not compile together, or a line that can match an empty string (every write would be a hit) | refuse every guarded write. The reason names the cause and never a line's text: for a list path that cannot be read, the system's reason (`Is a directory`, for example), `it is a named pipe or a device, not a file`, or `it cannot be read:` with the exception's name; for a file that is not UTF-8 text, `it is not UTF-8 text`; for a line that does not compile, its number, with its column where the error gives a position, or with the exception's name for too large a repeat count or groups nested too deep; for a line that can match an empty string, its number; for lines that do not compile together, no line |
  | a payload that is not JSON | allow, with a `script_error` breadcrumb |
  | a hit whose repository cannot be named, or whose visibility cannot be read | refuse, saying which |
  | content it cannot read: a missing body file, a program's output piped into the write or substituted into its content (`$(...)` or backticks, except `cat` of a file or of a heredoc, in a commit message, a body, title, notes, subject, comment or description flag, or a `gh api` field such as `body` or `query`), a git command run from a directory it cannot name | counts as a hit (a substitution in any other flag, such as `--match-head-commit`, is not content and is left as written) |
  | a remote that is not github.com, or a repository with no remote | out of scope, allowed |

- **Its ceiling.** It reads the shell as people write it. `eval`, a shell function, an alias, and a script file that runs `git` or `gh` are not followed, and an annotated tag's own message is not read. Three writes publish content that is not a word of the command, and are not read: `gh pr create --fill` (its title and body come from commits already pushed), `gh repo create --source --push` (the local history), and the asset files of `gh release create` and `upload`. It keeps accidents out of public repositories; it is not a boundary against a caller trying to get past it.
- **What a team's file can't set.** The list and what the guard remembers belong to this computer, so no bot's `env:` or `secret_files:` can set a key that starts with `PUBLIC_WRITE_GUARD_`. A bot that has the guard also can't set `HOME`, `PYTHONHOME`, `PYTHONPATH` or `BASH_ENV`. `config validate` names the bot and the key; remove the key.
- **The off switch**, host-wide and instant: `touch $CLAUDLOBBY_ROOT/state/public-write-guard/disabled`. It passes every call and records nothing, so `--check` names it.

To arm one canary bot, write the host's list and check it with `python3 "$CLAUDLOBBY_NATIVE_DIR/public-write-guard.py" --check`, the installation's copy that a bot session exports (it prints `ok` and the pattern count, never a term, and says so when the off switch is set). Then set the key in the manifest of an independent native canary (its own installation, data root and labels) and apply it there with that installation's own `claudlobby --root CANARY_DATA config apply` ([Managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)). An update is whole-installation; do not use a production manifest to simulate a one-bot canary. Hooks are read on demand once delivered, so the publication boundary is the gate. To widen it, set `defaults.public_write_guard: true`; a bot's own `false` still opts that bot out.

### `bots.<name>.mcp_direct_launch` / `fleet.defaults.mcp_direct_launch` (retired)

This key does nothing now (#3399). Every bot's local MCP servers start through the connector launcher, which runs an exactly pinned `npx` server, or a dated exact `uvx` pin, from the copy `host cache warm` installs under `$CLAUDLOBBY_ROOT/state/mcp/` (for its fragment's `_resolve_as_of` date when it has one), whichever bot runs it. A fleet file that still sets the key loads, and `config validate` reports it as `retired-key`. Remove it.

How a server starts, what the launcher checks first, and what it reports are in [`library/connectors/README.md`](../library/connectors/README.md#how-a-local-server-starts).

### `bots.<name>.guardrails` / `protocols` / `resources` / `lessons` / `principles` / `permissions` / `post_actions`

Lists of basenames from the corresponding `library/<dir>/`. Each gets appended to CLAUDE.md as its own section. Bot accumulates `defaults.<list>` + bot-level (deduped, order-preserved).

### `bots.<name>.expertise` (note: `persona` is deprecated)

The `persona:` key is accepted as a backwards-compatible alias for `expertise:` but emits a deprecation warning. Use `expertise:` in all new configs — `persona:` will be removed in a future release.

### `bots.<name>.telegram`

Telegram config for this bot. Fields: `handle` (bot username), `token_env` (the name of the env var holding the token, never the token: letters, digits and underscore, not starting with a digit, or the load refuses it, naming the bot, or `fleet defaults` when it is written there; an empty one is absent), `require_mention` (whether the bot responds only to @-mentions), `chat_id` (override fleet-level group).

`token_env` names the **env var** that holds the Telegram token (e.g., `TELEGRAM_TOKEN_LEAD`). The actual token lives in `.env`. The generator writes the env-var *name* into `bot.conf` as `TELEGRAM_TOKEN_ENV_NAME`; `claudlobby/_runtime_scripts/start-bot.sh` reads through to the actual token. This indirection lets you commit `fleet.yaml` publicly while keeping tokens in a gitignored `.env`.

Telegram fields support defaults merging — set common values (like `token_env`) in `defaults.telegram` and override per-bot as needed.

### `bots.<name>.tools`

Attach library tools — composited scripts rendered into `<bot_dir>/tools/`
(0755) at generate time. Each entry is a `library/tools/<name>/` (or fleet
overlay) directory ref; see `library/tools/README.md` for authoring.

```yaml
tools:
  - audit-tracker                  # bare ref — manifest param defaults
  - portfolio-snapshot:            # per-bot param overrides
      params:
        lookback_days: 30
```

- Params are compose-time structure (paths, cadence) baked into the rendered
  script; per-bot values override manifest defaults per key. Unknown param
  names and missing required params are validation **errors**.
- Secrets never pass through params — a tool declares runtime env vars under
  `env:` in its `tool.yaml` and reads them via `os.environ`; the validator
  warns when one is unset (same contract as MCP fragments), and `host doctor`,
  the hourly key check and `connector keys set` count it as a key the bot needs.
- `tools/` in the bot dir is compositor-owned: hand-edits are overwritten and
  files for detached tools are removed on every generate. Tool runtime
  outputs belong in `data/`.
- Note: this key previously held the tool allow/deny permissions block, which
  is now `tool_permissions:` (below). The old dict shape fails with a
  migration error.

### `bots.<name>.tool_permissions`

Control which Claude Code tools a bot may use. Two sub-fields:

- `deny: [Write, Edit, NotebookEdit]` — generates permission deny rules like `Write(**)` in `settings.local.json`. The bot cannot call these tools.
- `allow: [Agent, Bash, Read]` — generates permission allow rules. Useful when combined with auto-derived permissions from expertise profiles.

Naming a skill's or integration's `ask_grants` rule under `allow`, in exact text, is how a fleet grants it: the compositor drops that rule from `permissions.ask`, so the call runs without a prompt. This works from `defaults:` or on the bot. A broader allow rule, or another library item's `tool_grants`, does not drop an ask rule (see Auto-derived permissions below).

Deny wins over allow at the same layer. The validator warns if denied tools conflict with the bot's expertise (e.g., denying `Write` for a `software-engineering` bot).

### `bots.<name>.observability`

Controls fleet observability thresholds for heartbeat pulses and stuck-detection. Emitted as env vars in `bot.conf` for consumption by `claudlobby/_runtime_scripts/fleet-pulse.sh`, `claudlobby/_runtime_scripts/bot-vitals.sh`, and the dispatch watchdog.

```yaml
observability:
  pulse_interval: 300           # seconds between heartbeat pulses (default: 300)
  activity_stuck_threshold: 1800  # seconds of no tool-call activity before flagged (default: 1800; from ten minutes on at least an hour, while the turn waits on a command the bot started)
  dispatch_deadline: 86400      # default deadline, in seconds, for task assign/reassign without --expected-by (default: 86400 = 24h; 0 = open-ended)
  bridge_heal: true             # enable the keepalive Telegram-bridge auto-heal ladder (default: off)
  bridge_heal_max_attempts: 3   # heal bounce cap before escalation (keepalive default: 3)
  unassigned_check: true        # enable the reported-but-never-re-dispatched watchdog (default: off)
  unassigned_threshold: 7200    # seconds since the terminal report before flagging (default: 7200)
  unassigned_max_age: 86400     # stop reporting a strand past this age (default: 86400; <= 0 never stops)
```

`observability.reap_days` is retired (F18 closure, #1467): the event files it aged are gone and the plane's `plane prune` retention replaced them — a manifest that still sets it loads, and `claudlobby config validate` warns, naming the key.

**`dispatch_deadline` is the default deadline for routed work.** When `claudlobby task assign` or `task reassign` runs without `--expected-by`, it reads the fleet manager's resolved `observability.dispatch_deadline` and freezes now plus that many seconds as the assignment's `expected_by`. It does this once per request: a retry with the same `--request-id` keeps the deadline frozen the first time, never today's clock or config. The value is the manager bot's, after the system, fleet `defaults:` and bot tiers merge; a value set only on a worker does not change it. The default is 86400 seconds (24 hours) when no tier sets one.

`0` makes an omitted deadline open-ended, so the assignment never becomes overdue. `--expected-by none` asks for open-ended explicitly, whatever this field says, and `--expected-by <RFC3339>` sets the deadline directly. Because the default applies to every assignment routed without `--expected-by`, setting `0` removes the deadline from all of them. The field is still composed into each bot's `bot.conf` as `OBSERVABILITY_DISPATCH_DEADLINE` (see [environment-variables.md](environment-variables.md#observability)), but no current code reads that variable.

`pulse_interval` also sets the `fleet-pulse` timer's cadence. A whole number of minutes that divides an hour (60, 120, 180, 240, 300, 360, 600, 720, 900, 1200, 1800 or 3600) keeps the pulse anchored in this fleet's slot on the host. Any other value runs it on `OnUnitActiveSec=` with a slot for its first run only, and that slot lasts only until the copies drift back together; on a four-fleet host, 60 s copies did so within minutes to an hour.

The three threshold fields are optional integers with sensible defaults. `bridge_heal` is a boolean. Can be set in `defaults:` to apply fleet-wide; bot-level overrides (a per-bot `bridge_heal: false` opts a bot out of a fleet default-on). The validator warns if `pulse_interval` is `<= 0` or greater than `3600` (1 hour), if the retired `reap_days` is set at all, and if `bridge_heal_max_attempts` is outside `1..10`. There is currently no validation on `activity_stuck_threshold` or `dispatch_deadline`.

**`bridge_heal` must be set here, not via a `.env` tier.** The keepalive watchdog (`claudlobby/_runtime_scripts/keepalive.sh`) loads `bot.conf` only — it never sources the fleet `.env` tiers (those reach the bot's `claude` session via `start-bot.sh`, not the supervisor). Setting `OBSERVABILITY_BRIDGE_HEAL` in `defaults.env` (silently dropped) or a fleet `.env` file leaves keepalive's gate closed and the heal a no-op. This structured field is the one path that composes into every `bot.conf`, where keepalive's per-tick read picks it up. `bridge_heal` emits as the shell boolean `1`/`0` that the gate (`[ "${OBSERVABILITY_BRIDGE_HEAL:-0}" = "1" ]`) expects.

**`unassigned_check` is the mirror of the overdue-dispatch watchdog** (#1024). `overdue_dispatch` answers "work was sent and never came back"; this answers "work came back and nothing was sent" — a worker that reported terminal and was then forgotten. `activity_stuck` cannot cover it: a genuinely idle bot *is* idle, so keepalive re-stamps `.idle` and that branch never fires. The check emits `worker_unassigned` and pushes a debounced `[FLEET-PULSE]` line, exactly like `overdue_dispatch`.

It is **off by default** because it is the only pulse check whose subject is the *assignment loop* rather than a process: it reports that a human or manager stopped assigning, which a fleet with nobody to act on it can only read as noise. Managers are excluded automatically (a manager has no assigner, so reported-and-not-re-tasked is its resting state).

**`unassigned_max_age` is a trade in both directions, and the second one matters here.** Past the cap the check stops reporting a strand *and clears its debounce state*, so the emitted signal becomes indistinguishable from "the strand resolved" — a worker idle longer than the window goes quiet again. That is bounded rather than immediate (roughly 3–4 pushes at the default 6h renotify cadence before it lapses) and it is the same expiry `overdue_dispatch` already applies via `DISPATCH_OVERDUE_MAX_AGE_S`, so it is a deliberate symmetry rather than a gap unique to this check. But a check that exists to close a silent failure does reopen a narrower one at the far end: set `unassigned_max_age: 0` to refuse the trade and keep reporting indefinitely.

**These three must be set here, not via a `.env` tier** — the same constraint as `bridge_heal`, for a different reason. The composed fleet-pulse unit carries a fixed set of `Environment=` lines (`CLAUDLOBBY_ROOT`, `PATH`, `CLAUDLOBBY_FLEET`, `TELEGRAM_GROUP_CHAT_ID`, plus any `fleet_pulse:` knobs — see below) and `claudlobby/_runtime_scripts/fleet-pulse.sh` sources no `.env` file, so a fleet-tier `.env` setting never reaches it. `bot.conf` is the one path that does, and the per-bot granularity is useful in its own right: a deliberately parked bot can set `unassigned_check: false` and stop tripping the alarm without disarming the fleet.

Emitted env vars: `OBSERVABILITY_PULSE_INTERVAL`, `OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD`, `OBSERVABILITY_DISPATCH_DEADLINE`, `OBSERVABILITY_BRIDGE_HEAL`, `BRIDGE_HEAL_MAX_ATTEMPTS`, `OBSERVABILITY_UNASSIGNED_CHECK`, `OBSERVABILITY_UNASSIGNED_THRESHOLD`, `OBSERVABILITY_UNASSIGNED_MAX_AGE`.

### Fleet-pulse escalation (environment overrides)

`claudlobby/_runtime_scripts/fleet-pulse.sh` escalates to Telegram when the same critical event (`service_down`, `session_missing`, `unit_missing`, `crash_loop`, …) affects multiple bots within a short window. Every event over its threshold in one sweep goes out as one message (#2243).

Set these in the fleet-level `fleet_pulse:` block. The composer emits them as `Environment=` lines on the fleet-pulse timer unit, which is the only tier the script can read:

```yaml
fleet_pulse:
  escalation_threshold: 3
  escalation_window: 15
  escalation_chat_id: "-1001234567890"
  # The escalation chat's SENDER: the channel state dir of a bot that is a
  # member of that chat. Required with escalation_chat_id (#1771).
  escalation_state_dir: "~/.claude/channels/telegram-<bot-handle>"
  renotify_after_s: 21600
  rearm_window_s: 0
  stopped_remind_days: 3
  timeout_s: 300
```

Omit a key to keep the script's own default; the composer emits only what is set, so a default lives in exactly one place.

`claudlobby fleet notify`, and the alert a failed message write raises, read `escalation_chat_id`, `escalation_state_dir`, `renotify_after_s` and `rearm_window_s` from this block in the active configuration, so with a pair declared they escalate to the same target as the pulse (#2234).

A fleet that declares no pair sends those alerts to the fleet manager's own chat (its `telegram.chat_id`, else `telegram_group_chat_id`), posted by the manager's own bot (#2654). The manager's token is read from its channel state dir's `.env`, where the Telegram plugin keeps it. When the manager is not a channel bot, or that `.env` is not there (a manager whose token lives only in a `token_env` variable), the first other channel bot in that chat whose dir holds one posts them, the rule the pulse follows, and the command's stderr names it (#3127); with none holding one, the manager's post reads `failed`. A `TELEGRAM_GROUP_CHAT_ID` and `TELEGRAM_STATE_DIR` set together in the manager's `.env` tiers still come first. With no pair the pulse posts to the fleet chat, as the same rule picks a sender there. A manager with no chat, or one no channel bot is in, leaves those alerts in its pane only, and `claudlobby config validate` warns (`alert-pane-only`) when the fleet sets up Telegram: a fleet chat, or a bot that declares a `handle`, `chat_id` or `token_env`. An `escalation_chat_id` set without its `escalation_state_dir` is refused, not replaced by the manager's own.

`timeout_s` is the one key that is not an environment variable: it caps the sweep itself, and `claudlobby fleet pulse` reads it from this block, so a hand run gets the same cap as the timer (#2059). Unset, the cap scales with load: 120 s × load1 per CPU, from 120 up to 233 s, which keeps a run and its stop under the default 300 s pulse cadence. A scheduled run also ends by the largest cap (233 s unset), counted from its unit's start: a slow CLI start cuts the sweep short instead of lengthening the run, and a run with no time left starts no sweep. That ceiling matters because a sweep holds the host's runtime lock while it runs, and `host update apply` waits for one already under way before it stops anything; a run past the fleet's pulse interval also delays its next tick. Set a longer `timeout_s` only with that trade in mind; it is clamped to 30-3600 and `claudlobby config validate` warns outside it. A sweep that reaches its cap is stopped (SIGTERM, then SIGKILL after 10 s, then at most 1 s for it to exit) and exits 8. The pulse's systemd unit also carries its own limit, `TimeoutStartSec=` at the largest cap plus the stop's budget, 21 s for the grace, the reap and the CLI's exit (254 s unset), with `TimeoutStopSec=1`, which ends a run that cannot stop itself; launchd has no equivalent. Its summary file is replaced by one that starts `TIMED OUT` and names what the tick skipped, and the last complete summary is kept beside it as `<fleet>.pulse-summary.last-complete.txt`.

> **Do not put these in a `.env` file.** Earlier revisions of this section said to
> use the fleet `.env` or to edit the unit's environment. **Neither worked** (#1120):
> the timer unit sources no `.env` at any tier, and the unit is generated — a
> hand-edit is reverted by the next `generate`, and its first line says so. Both
> paths failed silently, which is why they are now a `claudlobby config validate --runtime` FAIL
> (`fleet_pulse_env_inert`) rather than something an audit finds weeks later.

The composed env vars, and what each does:

| Env var | Default | Purpose |
|---------|---------|---------|
| `FLEET_PULSE_ESCALATION_CHAT_ID` | _(unset)_ | Operator override for where fleet-pulse escalations go, read by every env-less alert path through the shared `resolve_alert_target`. That resolver returns the chat **and its sender** (the channel state dir tg-post reads the token from) as ONE pair from ONE source (#1771): this override pairs **only** with `FLEET_PULSE_ESCALATION_STATE_DIR` below, and without it the escalation is **refused** — a WARNING that names the variable, and a debounced `alert_target_refused` alert to the manager's pane and the plane — never sent with a guessed token. `creds-check` refuses the same pair, but its own `alert_target_refused` notice **does** reach Telegram: it unsets the refused chat, so the alert resolves afresh onto the scanned bot's own chat — a consistent pair, never the refused one — while its per-credential alerts reach only its log, its state and that notice. With no override, the composed `TELEGRAM_GROUP_CHAT_ID` pairs with a channel bot in this fleet whose own chat it is, the fleet manager first (#3127; none is refused); with neither, one bot's own chat is used, sent by the bot the same rule picks in it. |
| `FLEET_PULSE_ESCALATION_STATE_DIR` | _(unset)_ | From `escalation_state_dir`: the escalation chat's declared sender — the channel state dir of a bot that is a **member** of that chat (`~` and `$HOME/` are expanded at generate time, because a unit does not expand them). An escalation chat is by design nobody's own group chat, so no bot can be matched to it; this is its only partner. `claudlobby config validate` warns when the chat is set without it. |
| `FLEET_PULSE_ESCALATION_THRESHOLD` | `2` | Number of distinct bots that must hit the same critical event within the window to trigger escalation. |
| `FLEET_PULSE_ESCALATION_WINDOW` | `10` | Lookback window, in minutes, for counting affected bots. |
| `FLEET_PULSE_RENOTIFY_AFTER_S` | `21600` (6h) | Age at which a debounce marker re-fires, so an unresolved episode is not announced once and then silent forever (#831). A notice that comes again says how often it came and how long the problem has lasted (#1089). The overdue page does not use it: each overdue assignment pages once, and `task recheck` re-asks about it once a day (#2457), so a fleet that sets `TASK_RECHECK_ENABLED=0` gets the one page and no reminder after it. `0` disables the re-fire. |
| `FLEET_PULSE_REARM_WINDOW_S` | _(lib-common default)_ | Bounds debounce re-arming during a known crashloop. `0` disables the bound. |
| `FLEET_PULSE_STOPPED_REMIND_DAYS` | `3` | From `stopped_remind_days`: a bot stopped through `bot stop` raises no alert, and its manager gets one reminder push once it has been stopped this many days, then one every as many days again (#2243). While the manager itself is stopped, one message for the whole team goes to the team's chat instead, on the same days, and no other bot's reminder is raised. `0` turns both off. |

Without it the sender is the fleet manager whenever it can send to the chat, and a bot taken by name instead is logged with the reason (#3127). Set `FLEET_PULSE_ESCALATION_CHAT_ID` and its state dir to choose the chat and its sender yourself.

### `bots.<name>.hooks`

Per-bot Claude Code hooks, appended to fleet defaults. Each event (e.g., `PreToolUse`, `PostToolUse`) contains a list of hook entries:

```yaml
hooks:
  PostToolUse:
    - command: "notify-manager.sh"
      matcher: "Bash"
      timeout: 30
```

Hook entry fields:

| Field | Description |
|-------|-------------|
| `command` | Shell command to run (required for type: command) |
| `matcher` | Tool name filter: `"Bash"`, `"Write\|Edit"`, `"mcp__.*"`, or omit for all tools |
| `type` | Hook type: `command` (default), `http`, `prompt`, `agent` |
| `timeout` | Seconds before timeout (default: 600 for command) |
| `async` | Run in background without blocking (default: false) |

The compositor transforms the flat fleet.yaml format into Claude Code's nested matcher-group format in `settings.local.json`.

### `bots.<name>.sandbox`

Sandbox network and filesystem allowlists, written to `settings.local.json`. Merged with defaults (lists unioned, bools overridden).

- `enabled` — turn the sandbox layer on or off for this bot. Omitted (or `None`), it takes `defaults.sandbox.enabled`; if neither sets it, it is `false`, and the global `settings.json` setting is not inherited.
- `network_allowed_domains` — hostnames the bot may access (e.g., `api.github.com`, `"*.anthropic.com"`)
- `filesystem_allow_write` — additional writable paths beyond the bot directory
- `auto_allow_bash` — skip Bash tool permission prompts when running in sandbox mode

Both lists are written to the bot's settings whether the sandbox is on or off. With `enabled` off or not set they are not applied, unless the computer's managed settings turn the sandbox on. `claudlobby config validate` says so in a `note:` line, which never changes its exit status. Before you turn the sandbox on, check that the lists name everything the bot needs. The lists cover hosts and folders only. The sandbox also keeps commands from Unix sockets, which `claudlobby message send` needs to reach another bot's tmux, so try it with one bot first. In the permission mode `bypassPermissions` Claude Code connects to a host that is not listed without asking, so there the network list alone is no limit.

### `fleet.defaults.projects` / `bots.<name>.projects`

The git projects a bot works on. Each bot keeps its own clone of each one at
`<bot-dir>/projects/<name>`; no folder is shared between bots.

```yaml
defaults:
  projects:
    - name: first-project                # [a-z][a-z0-9-]{0,39}; the copy's folder and the project key
      origin:
        local: /home/you/claudfather-projects/first-project.git   # a shared bare repository
      merge: ask                         # the only setting: the owner approves each merge
```

`origin` is exactly one of `local:` (the absolute path of a bare repository on
this computer, inside the account's home and outside its protected folders such
as `~/.ssh`, `~/.config` and the Claude profile, with no link anywhere below the
home; letters, digits and `._/@+-` only) or `github: OWNER/NAME`. A bot's own `projects` list replaces the fleet
default. Names are unique, and two bots naming one project must agree on its
origin and merge setting.

At each start, `start-bot.sh` clones every declared project the bot has no copy
of. An existing copy is left exactly as it is, never deleted, reset or cloned
over. A copy that cannot be made (the path is a link or not a clone, it clones
another repository, or the clone failed) records the critical
`project_clone_failed` event and the bot starts without it.

A bot with projects also gets a composed `.gitconfig`: the operator's own
`~/.gitconfig` first, then a commit identity of the bot's name and
`<bot>@<fleet>.invalid` (a GitHub App identity, where one is composed, wins).
Work reaches a local project's `main` only through `claudlobby project merge`,
which only the fleet's manager (the lead) runs, after the owner approves that
exact commit; the shared repository refuses every push to `main`, and each
bot's settings deny changing the shared repository by hand. These are guards
against mistakes, not a wall between bots: every bot runs as the same account
([task permissions](architecture/task-permissions.md#merging-into-a-local-git-project)).
Each project is also a derived registry project at tier `review`
([projects-yaml-schema.md](projects-yaml-schema.md#it-is-the-override-not-the-prerequisite)).
A declared `projects.yaml` does not drop them: each stays in the registry at tier `review`, unless projects.yaml declares the same key, whose entry adds its bar to that project. Fleets without `projects` compose as before.

A team whose bots all keep `defaults.projects` (no bot has its own list) can add
or remove one local project at a time through the managed updater
(`claudlobby.projects_edit`), in the same reviewed slot as a mission edit. The
change splices one item into the list, or takes one out, leaving every other
byte of the team file; it is refused when a bot has its own `projects`, when
the list is flow style or carries an anchor or alias, when the team's published
files are no longer what its declaration renders, or when another update is
pending. A GitHub project, a project `projects.yaml` gives its own bar and a
team's last project cannot be removed this way. The update restarts every
enrolled bot on the computer. An added project's copies are cloned as each bot
starts; a removed project's copies stay where they are, and its key leaves the
registry, so `--project` refuses it from then on.

### `bots.<name>.mounts`

Symlinks to external host paths, created under `<bot-dir>/mounts/<name>`. Useful for giving a bot access to files outside the repo (e.g., Home Assistant config).

```yaml
mounts:
  ha-config: /path/to/homeassistant/config
```

The folder has to be inside your home folder or the bot's own, also where a link leads. Any other mount is left out: the bot gets no link for it, the rest of the team works as before, and `claudlobby config validate` names it (`mount-left-out`). It also names a mount inside your home folder that can't be followed, such as one below a folder that you can't open; that one holds back `claudlobby update` and `claudlobby config apply` until you put it right or take it out.

Edits write to the real location via the symlink. Stale symlinks (removed from config) are cleaned up on re-generate.

A mount named `project` is also the bot's local project. When the fleet has no `projects.yaml`, each distinct `project` folder becomes a derived project named after the folder ([projects-yaml-schema.md](projects-yaml-schema.md#it-is-the-override-not-the-prerequisite)).

### `bots.<name>.external_paths`

Declarations that bless absolute paths **outside** the fleet overlay so a compose source may reference them. The compositor runs a **deny-by-default source guard**: any absolute path written into a compose source (a bot's `env`, an MCP fragment's `args`, a permission grant, a timer script, …) fails `generate` unless it is either **anchored** on a composer path or **declared** here.

Prefer anchoring. A path *inside* the fleet is written against one of the three composer anchors, and the compositor derives its real, migration-safe location:

| Anchor | Resolves to |
|--------|-------------|
| `${FLEET_ROOT}` | the fleet overlay root |
| `${BOT_DIR}` | this bot's runtime dir |
| `${CLAUDLOBBY_ROOT}` | the install root |

```yaml
env:
  PRINTIFY_MCP_ENTRY: "${FLEET_ROOT}/runtime/bots/kev/data/printify-mcp/dist/index.js"
```

`external_paths` is only for a genuine dependency that truly lives outside the fleet — a host mount source, a system tool tree. Each entry is a `{path, purpose}` mapping; `purpose` is required (it is the verifiable justification — a YAML comment is invisible to the guard):

```yaml
external_paths:
  - path: /var/lib/printify/data       # exact path
    purpose: printify persistent data volume
  - path: /opt/vendor-tool/**          # or a subtree, trailing /** only
    purpose: vendored CLI the bot shells out to
```

Rules enforced at parse time: the path must be absolute (declare the expanded form — `~` and relative paths are rejected); no `..`; a trailing `/**` blesses a whole subtree but only on a segment boundary and only below a breadth floor of two leading path segments (never `/**`, `/opt/**`, or another root-adjacent width). A `/**` declaration matches the prefix and anything below it (`/var/lib/printify/**` blesses `/var/lib/printify/data/x` but never the sibling `/var/lib/printify-secret`). Set in `defaults:` to apply fleet-wide; bot-level entries union with the defaults.

For a host path a bot should *read and write through the bot dir*, prefer `mounts:` (a managed symlink) over a raw `external_paths` grant.

`claudlobby config validate --runtime` reports finding kinds and severities for this surface: `INFO` for covered external declarations, `WARN` for a declaration that covers nothing (declaration rot), and `FAIL` for a path-classified value that is **undeclared and unanchored in a fleet-tier `.env`** (`<bot_dir>/.env`, `local/<fleet>/.env`) — the runtime-sourced surface ordinary validation cannot see. The public result omits values and path details; a host-tier `root/.env` / `~/.env` value warns. Rendered `tools/` scripts are scanned for improper fleet paths on the same footing as the other emitted wiring.

### `bots.<name>.secret_files`

Maps an env var **name** to a **fleet-relative path** of a secret file — service-account keys,
credentials that live inside the fleet overlay rather than as a single `.env` value. Fleet-relative
by contract: an absolute path, a `~`-relative path, or a path containing `..` is rejected at
`generate`, so the composed line is always derived from `${FLEET_ROOT}` rather than hand-typed.

```yaml
bots:
  kev:
    secret_files:
      GOOGLE_SERVICE_ACCOUNT_JSON: secrets/kev-service-account.json
```

Composes into `bot.conf` as `export GOOGLE_SERVICE_ACCOUNT_JSON="$FLEET_ROOT/secrets/kev-service-account.json"`
— the path is derived and migration-safe, but the *file itself* (like any fleet secret) belongs in
`local/<fleet>/` and is never committed. Fleet-then-bot merged, bot winning, same shape as `env:`.
Some names can't be set here or in `env:`: `CLAUDLOBBY_ROOT`, `CLAUDLOBBY_NATIVE_DIR` and `CLAUDNA_STATE_DIR`,
names that start with `PUBLIC_WRITE_GUARD_` or `GH_MENTION_`, for a team with projects names that start with `PROJECT_TIER_` or `PROJECT_REPOS_`,
and for a bot that has the public-write guard
[those that it needs](#botsnamepublic_write_guard--fleetdefaultspublic_write_guard).

### `bots.<name>.permission_mode`

String (default `null`). Sets the `--permission-mode` flag on the Claude Code CLI, providing more granular control than `dangerously_skip_permissions`. When set, this field takes precedence over `dangerously_skip_permissions`. When **neither** this nor `dangerously_skip_permissions` is set, the compositor emits a conservative default of `--permission-mode acceptEdits` — edits are auto-accepted while the composed allow/deny lists are still enforced.

Valid values:

| Mode | Behavior |
|------|----------|
| `"default"` | Prompt for every tool call |
| `"acceptEdits"` | Auto-approve file edits, prompt for others |
| `"bypassPermissions"` | Skip all permission prompts (equivalent to `dangerously_skip_permissions: true`) |
| `"plan"` | Plan mode — read-only exploration, no writes |
| `"dontAsk"` | Skip tool calls that would require permission instead of prompting |
| `"auto"` | A classifier approves or blocks each call the deny rules and the narrow allow rules leave open (broad allow rules are set aside), and a block is reported to Claude. Some cases still prompt, and a session that cannot use auto mode starts in the prompting mode: see [Auto mode behaviors](decisions/permissions-model.md#headless-mode-behavior) |

Can be set in `defaults:` to apply fleet-wide; bot-level overrides.

### `bots.<name>.dangerously_skip_permissions`

Boolean (default `false`). Set to `true` to run the bot with `--dangerously-skip-permissions`, which bypasses all tool-call permission prompts **and** the composed allow/deny lists. This is an explicit opt-in: when neither this nor `permission_mode` is set, the compositor's conservative default is `--permission-mode acceptEdits`, which is headless-safe without bypassing the permission lists. Superseded by `permission_mode` when both are set. Can be set in `defaults:` to apply fleet-wide; bot-level overrides.

### `bots.<name>.skip_auto_permission_prompt` / `bots.<name>.skip_dangerous_mode_permission_prompt`

Booleans (default `true` for both). Set `settings.local.json`'s `skipAutoPermissionPrompt` /
`skipDangerousModePermissionPrompt` — the first-run interactive consent prompts Claude Code would
otherwise show before auto-accepting edits or entering a dangerous permission mode. Distinct from
the `--dangerously-skip-permissions` CLI flag above: these suppress the one-time interactive
first-run prompts a headless, supervised bot would otherwise hang on with no terminal to answer
them. Can be set in `defaults:`; bot-level overrides.

### `bots.<name>.skill_overrides`

Mapping of skill name to one of Claude Code's `skillOverrides` states: `"on"`, `"name-only"`,
`"user-invocable-only"` or `"off"`. Composed into `settings.local.json` as `skillOverrides`. It
merges per skill: the built-in default, then `defaults.skill_overrides`, then the bot's own, so
naming one skill keeps the default for the others. Quote each state: YAML reads a bare `on` or
`off` as a boolean, which is refused.

The built-in default is `{auto-mode-setup: "off"}` (#1388). Once auto mode has blocked several
actions, Claude Code ends a turn on a dialog, "Teach auto mode about your environment?", offering
to run `/auto-mode-setup`. No one at a bot's pane answers it, and an accepted draft would be
written to `~/.claude/settings.json`, which every bot running as that user shares. `"off"`
removes both the command and the offer. To turn them back on for a fleet:

```yaml
defaults:
  skill_overrides: {auto-mode-setup: "on"}
```

### `bots.<name>.auto_compact_window`

A whole number of tokens from `100000` to `1000000` (default `700000`), or `auto`: the
autocompact window, the context size Claude Code compacts the bot's conversation within. Claude
Code checks its count of the context between requests and compacts once the count has passed the
window less its own autocompact buffer, which `/context` on Claude Code 2.1.322 shows as 33k
tokens. The count can run below the real context: in a live run on 2.1.322 at a window of
`100000`, reading files of numbers, Claude Code compacted with its count (`pre_tokens`) at
83,661 while the context held about 95,000 tokens. One large step, such as several file reads in
one response, can carry the context past the window before that check, and if the compaction
fails ("Not enough messages to compact"), the request still goes out. Can be set in `defaults:`;
bot-level overrides.

- **A number** composes a top-level `autoCompactWindow` into `settings.local.json`: the window
  for every model. Claude Code caps the window at the model's own context window, so a model
  with a 200,000-token window keeps its own. A `CLAUDE_CODE_AUTO_COMPACT_WINDOW` in the bot's
  environment takes precedence over the setting. Claude Code drops a value outside the range
  without a word, so the parser refuses one.
- **The default, `700000`,** is the window a bot's conversation compacts within when no key is
  set. With nothing set, a current model with a native 1M window has a window of 400,000 tokens
  and compacts at about 367,000, or later in some cases, Claude Code's docs say; before 2.1.334
  that window was 1M. So the default is larger than Claude Code's own window on these models. The
  bound is a number of tokens, so it means the same on any host, which is why it is a package
  default rather than a number each host tunes.
- **`auto`** leaves the window to Claude Code. It composes `modelSettings`, naming each model
  Claude Code gives a native 1M window `{"autoCompactWindow": "auto"}`: Claude Code's own window,
  the one it uses with nothing set.
- **Either form stops an offer nobody answers** (#1388). On a model with a native 1M window,
  Claude Code can end a turn past 200,000 tokens on "We recommend compacting earlier … Want to
  autocompact at 400k tokens instead?". The answer is kept per account and model in the global
  config that every bot running as that user shares, so a new account or a new model asks again.
  A window set in local settings stops the asking.

A window set in user settings (`~/.claude/settings.json`) no longer reaches the bot: with a
number on any model, with `auto` on the models below. Set it here instead. The models are
`NATIVE_1M_MODELS` in `claudlobby/known_values.py`, from Claude Code 2.1.316's model registry plus
Opus 5.6, Sonnet 5.6, Fable 5.2 and Mythos 5.2, from Anthropic's model pages;
under `auto`, a model Claude Code adds later can ask again until it is added there.

```yaml
defaults:
  auto_compact_window: 400000
```

### `bots.<name>.agent_cli`

Set `agent_cli: codex` on a bot or in `fleet.defaults`. A bot can override that choice with `agent_cli: claude`. Omitting it everywhere or setting it to `null` selects Claude Code. Any other value fails to parse.

Run `claudlobby --json config validate --render` to see each bot’s instruction file, native settings and any holds without writing to its folder. A Codex bot receives `AGENTS.md`, skills under `.agents/skills`, tools under `tools` and project settings in `.codex/config.toml`. Its private home keeps its login, hook review and conversation history. A Claude bot keeps `CLAUDE.md` and its Claude settings.

**Execution is still held in this build** (#2149). Codex needs an approved CLI and matching tool host for the bot’s role and platform, an explicit Codex model and effort, and operator review of its hooks. The initial profile supports no channels or configured MCP servers. Check inherited choices, including [the team’s hook settings](#fleetsystem_defaults), if the preview reports a hold. A held bot cannot be published or silently switched to Claude.

`runtime:` was this key's draft spelling and is not read. A `runtime:` key in a bot stanza or under `defaults:` gets a `retired-key` warning naming `agent_cli:`, and is an **error** when its value is not the CLI the bot runs (`runtime: codex` would otherwise run `claude` in silence).

`agent_cli` is the one name for this value everywhere: the `fleet.yaml` key, `CLAUDLOBBY_AGENT_CLI` in `bot.conf`, the bot keyframe's `agent_cli` and the session join key `(agent_cli, session_id)` (`session_alias(id, agent_cli)`, #2145 F2). It is not `runtime`, which already names release activation, the Claude Code binary update (`host update runtime`) and the composed-output audit (`config validate --runtime`) (#1997).

### `bots.<name>.remote_control`

Boolean. Controls whether the bot runs with `--remote-control`, Claude Code's Remote Control session. When omitted, it is enabled only for a Claude Code fleet manager. An explicit value on the bot, or in `defaults:`, wins in either direction, so a worker opts in with `remote_control: true` and a fleet that wants it nowhere sets `defaults: {remote_control: false}`. `config explain bot.remote_control --bot <bot>` reports an unset value as `source: role_default`, decided by `fleet.manager`.

Two behaviours change with it. While Remote Control is up, Claude Code arms neither its own automatic continue nor its usage-limit menu at a usage limit; without it, both arm, and the menu's options can come in any order, usage credits first included. keepalive chooses "Stop and wait for limit to reset", or "Wait for limit to reset", only by that exact label (`keepalive.sh`, #996), and no framework send types into a pane while a menu holds it (`pane_is_menu` in `lib-common.sh`). And a plain-text answer to a Telegram message reaches Telegram through Remote Control's relay (`plane-rc-relay-out.sh`), so a bot without it answers through the channel's reply tool only.

### `bots.<name>.account_connectors` / `fleet.defaults.account_connectors`

Boolean. `false` means the bot doesn't use the connections, such as Gmail or Google Calendar, that a person added to the claude.ai account the bot runs on: the bot's generated settings then hold Claude Code's `disableClaudeAiConnectors: true`. Set it under `fleet.defaults` so a bot that joins later gets it too; a bot's own value wins. The ready-made teams ship with `false`. Unset, or `true`, writes nothing, so Claude Code decides as it does today.

`true` does not turn connections on: Claude Code obeys a `disableClaudeAiConnectors: true` from any settings file, so if the person's own settings have it, they stay off for the bot as well.

`gmail` and `google-calendar` in `library/connectors/` need these connections. `config validate` refuses a bot that lists one while its value is `false`. The skills `emails`, `calendar` and `network` name the same tools; a bot that has one of them is not refused, so give it another way to that data. The servers that the team file sets up itself are not affected.

### `bots.<name>.prompt_suggestions`

Boolean (default `false`). Controls `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION` env var. When true, Claude Code shows autocomplete prompt suggestions. Headless bots don't need them — only enable for interactive use. Can be set in `defaults:`.

### `bots.<name>.disable_nonessential_traffic`

Boolean (default `true`). When true, emits the **RC-safe granular trim set** into `bot.conf` — `DISABLE_AUTOUPDATER` (claudlobby manages Claude Code updates itself), `DISABLE_ERROR_REPORTING`, `DISABLE_BUG_COMMAND`, and both feedback-survey spellings — suppressing the interactive prompts and background jobs a supervised bot must never see. It deliberately does **not** emit `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` or `DISABLE_TELEMETRY`: Claude Code gates remote-control behind feature-flag evaluation that rides the telemetry channel, so either of those silently disables `--remote-control` and every channel reply with it (the July 2026 fleet-wide Telegram outage — #533). Telemetry therefore stays enabled on channel/RC bots; the validator errors if either RC-killing var is reintroduced via `env:` on a bot that uses remote-control or channels. Set false to omit the trim set entirely. Can be set in `defaults:`.

### `bots.<name>.spinner_tips_enabled`

Boolean (default `false`). Sets `spinnerTipsEnabled` in `settings.local.json`. When false, Claude Code omits the "Tip:" lines shown while working. Can be set in `defaults:`.

### `bots.<name>.preferred_notif_channel`

String (default `notifications_disabled`). Sets `preferredNotifChannel` in `settings.local.json` — the OS notification channel. A supervised headless bot has no desktop, so notifications are disabled by default. Can be set in `defaults:`.

### `bots.<name>.prefers_reduced_motion`

Boolean (default `true`). Sets `prefersReducedMotion` in `settings.local.json`, stopping Claude Code from drawing the animated spinner. Safe for supervised bots because keepalive liveness is marker-based (`data/.last-tool-call`), not spinner-based. Can be set in `defaults:`.

### `bots.<name>.channels`

List of channel plugin identifiers. Claude Code defaults to `["plugin:telegram@claude-plugins-official"]`. Codex defaults to `[]` and rejects a nonempty channel list, including one inherited from the fleet. Each entry generates a `--channels <name>` CLI flag. Override to use a different messaging plugin or disable channels entirely with an empty list — an explicit `channels: []` wins over the default (presence-based override, fixed alongside #533; previously the empty list was silently ignored). Can be set in `defaults:`.

### `bots.<name>.extra_flags`

List of additional CLI flags appended to `CLAUDE_FLAGS` in `bot.conf`. Use for any Claude Code flags not covered by dedicated fields. Bot-level list appends to defaults (deduped). Example: `["--verbose"]`.

### `bots.<name>.claudna_version` / `claudron_vault_path` / `claudosseum_tenant_id`

Ecosystem-aware fields connecting bots to clauDNA, Claudron, and Claudosseum. All optional; emitted as env vars in `bot.conf` when set.

| Field | Env var | Purpose |
|-------|---------|---------|
| `claudna_version` | `CLAUDNA_VERSION` | A separate version hint; exports this variable and does not pin the installed plugin. |
| `claudron_vault_path` | `CLAUDRON_VAULT_PATH` | Full path of the Claudron **vault root** (e.g., `"/srv/vaults/my-vault"`) — not a per-bot sub-path; one vault is one tenant. The bot's `claudron` CLI resolves the vault from this env var (Claudron `documentation/specs/CLI_CONTRACT.md` §Environment) and takes it as written, from the folder it runs in, and so does whatever else reads the variable. Only the session hooks get a relative path or one with `~` made full. So write it out from `/` on: no relative path, no `~`, no `${...}`. |
| `claudron_session_loop` | _(none — gates hook/grant composition, not an env var)_ | Wires the Claudron session loop: composed SessionStart/PreCompact/SessionEnd hooks plus a narrow allowlist of `claudron` CLI verb grants. Tri-state boolean — unset defaults to `true` exactly when `claudron_vault_path` is set, `false` otherwise; set explicitly only to override (e.g. `false` on a vault-wired bot meant to reach the vault by hand-run CLI alone). `true` with no `claudron_vault_path` is a `claudlobby config validate` error. See `documentation/integrations/claudron-integration.md`. |
| `claudosseum_tenant_id` | `CLAUDOSSEUM_TENANT_ID` | Tenant identifier for Claudosseum telemetry (e.g., `"tenant_abc123"`). Bots emit structured signal to this tenant when configured. |

Can be set in `defaults:` (fleet-wide) or per-bot (bot overrides default). The validator warns if `claudron_vault_path` is set but the **`claudron` CLI is not reachable**, the path is not a full one, or it does not resolve to a vault — the CLI is the fleet-consumption door (Claudron `documentation/guides/INTEGRATION.md`). It does *not* check for an MCP server: that door is demand-gated and unbuilt (decision C).

### `bots.<name>.autonomous_runner`

Configures a bot to run a skill autonomously on a schedule. When set, the compositor generates autonomous runner instructions in the bot's `CLAUDE.md`.

```yaml
autonomous_runner:
  skill: "sweep"                # required — skill name to run
  cadence: "4h"                 # required — execution frequency, <N><m|h|d>
  target_repo: "my-org/my-repo" # required — target repository
  args: "--label bug"           # optional — additional arguments passed to the skill
  picker:                       # optional — how to select work items
    type: "github_issues"       # picker type (default: "github_issues")
    label: "bug"                # filter label (default: null; required when type is github_issues)
    state: "open"               # issue state filter (default: "open")
    score_by: "recency"         # scoring strategy (default: "recency")
  bypass:                       # optional — risk-based bypass config
    risk_classifier: "structural_vs_mechanical"  # classifier name (default)
    block_on: ["structural"]    # risk levels that block execution (default)
    on_bypass: "comment_and_label"  # default; or comment_only, exit_silent
  pre_hooks: []                 # optional — /claudna: skills to run before skill execution
  post_hooks: []                # optional — /claudna: skills to run after skill execution
  on_outcome:                   # optional — routing based on skill outcome
    completed: "report"           # keys: completed, bypassed, needs_input, blocked, partial
    blocked: "report_and_pause"   # actions: report, report_and_pause, silent
```

All sub-fields except `skill`, `cadence`, and `target_repo` are optional with sensible defaults. Cannot be set in `defaults:` — must be per-bot (each bot's autonomous schedule is unique).

### `bots.<name>.startup_prompt`

Jinja2-templated string sent to the bot on startup. Available placeholders: `{{ bot_id }}` (the fleet.yaml key — what `claudlobby brief --bot` takes; `bot_name` is its `name` and may differ), `{{ bot_name }}`, `{{ fleet_name }}`, `{{ telegram_group_chat_id }}`, `{{ telegram_handle }}`. Apart from template marks (`{{ }}`, `{% %}`, `{# #}`), it is sent exactly as written. It is sent as one line, so a line break becomes a space. Written to `bot.conf` as `STARTUP_PROMPT`.

**Omit this field and a bot composes a read-then-act default instead of an idle instruction** (#1633): read `CLAUDE.md`, invoke `/fleet-ops`, confirm identity with `claudlobby --json context show`, then read `claudlobby --json brief` (or the brief already injected at session start when `brief.on_start` is armed). Act on open rows, report blockers, then idle and await messages. A refused read must be reported rather than bypassed by guessing context from environment variables. Set `startup_prompt` under `bots.<name>` only when a bot needs custom coaching; `fleet.defaults.startup_prompt` is not a supported field.

## Auto-derived permissions

The compositor auto-derives permission entries in `settings.local.json` from several sources. These don't require explicit `tool_permissions:` config — they're generated automatically.

| Source | What it generates |
|--------|-------------------|
| **Guardrails** | `library/guardrails/<name>.md` frontmatter can declare the same `permissions: { allow_all, allow, deny, bash_allow }` shape as expertise — guardrails are usually deny-only (their rare allows merge alongside expertise's). |
| **Expertise profiles** | `library/expertise/<name>.md` frontmatter can declare `permissions: { allow_all, allow, deny, bash_allow }`. Merged across all expertise files. |
| **MCP servers** | `server.tools` in `library/connectors/<name>/connector.yaml`: `read_only` lists tool names → generates `mcp__<server>__<tool>` allow patterns; `all` → `mcp__<server>__*`. |
| **Channel plugins** | Bots with a Telegram handle get allow rules for `mcp__plugin_telegram_telegram__*` tools. |
| **Skills** | Each skill generates `Skill(<name>)` and `Skill(<name>:*)` allow patterns, plus any `tool_grants` (Bash/MCP/bare tools) the skill's own frontmatter declares. |
| **Configured session resume** | The built-in resume default or `bots.<name>.env.SESSION_RESUME_COMMAND` naming a selected plugin Skill or equipped local Skill derives only `Skill(name)`. This grants the whole Skill (all its modes), not just resume arguments or underlying tools. Empty/native/opaque entries derive no new grant. Runtime-only `.env` overrides require explicit `tool_permissions.allow` for a different Skill; deny/ask policy remains authoritative. |
| **Skill and integration ask and deny rules** | A skill's or integration's frontmatter `ask_grants` generate `permissions.ask` rules, and its `deny_grants` are appended to the deny list. `permissions.ask` is written only when a rule survives, so a bot with none keeps the same file. |
| **Claudron session loop** | When `claudron_session_loop` resolves true, a narrow allowlist of `claudron` CLI verb grants (never a `Bash(claudron *)` wildcard). |
| **Base tools** | `Read`, `Grep`, `Glob` are always allowed when an allow list is non-empty. |

Layering order (later layers win on conflict): guardrails → expertise → MCP contracts → channels → skills → fleet defaults → bot-level. Bot-level deny always wins. (Sibling-bot directory isolation is a separate, always-on deny layer beneath all of these — see `permissions-model.md`.)

Ask rules do not follow that order. An ask rule prompts in every permission mode, auto included, and wins over an allow rule that also matches; the fleet drops one by naming the same rule, in exact text, under `tool_permissions.allow` (see above). An ask rule that carries an absolute path is held to the same anchoring rule as an allow grant (see `external_paths`). A `deny_grants` rule is a deny: a matching call is refused in every permission mode and no allow rule overrides it. A rule matches the command's text, so it stops the plain form of a call and not every way of making it; do not present one as the only gate on a change.

### `isolation` — shared-config isolation (opt-in, #1665)

Layer 0 denies each fleet sibling's bot **directory**. Most cross-bot content is not there: a session transcript lives in the shared Claude config dir, beside the shared prompt history, the OAuth credential and the account config, and none of those, no `.env` tier, and nothing in the install root is named by Layer 0. `isolation.shared_config: true` adds **Layer 0b**, which names them.

```yaml
defaults:            # or bots.<bot>:, which wins over defaults
  isolation:
    shared_config: true          # strict YAML boolean; default false
    exempt: [account_config]     # union of both tiers; restores a READ only
```

| Class | What it denies | Tools |
|---|---|---|
| `transcripts` | every other bot's transcripts on the host, keyed by bot NAME so a `move-bot` keeps them covered | Read + Edit |
| `history` | `history.jsonl` in each config dir on the host | Read + Edit |
| `credentials` | `.credentials.json` in each config dir | Read + Edit |
| `account_config` | `.config.json*` and `.claude.json*` in each config dir, and `~/.claude.json*` | Read + Edit |
| `env` | `~/.env*`, the root `.env`, `.env.bak*`, `.env.tmp-*` and `.env.lock`, every fleet's `.env*`, every bot's `.env*` — **its own included** — and [the keys that are files](env-file-grammar.md#keys-that-are-files), `state/keys/` | Read + Edit |
| `install_root` | the install's `claudlobby/_runtime_scripts/`, `claudlobby/`, `library/`, `templates/`, `bin/` | Edit only |
| `telegram` | every other bot's Telegram state dir, token included | Read + Edit |
| `config_surfaces` | `settings.json`, `settings.local.json`, `CLAUDE.md`, `hooks/`, `skills/`, `plugins/`, `agents/`, `commands/` in each config dir | Edit only |

`exempt` accepts `account_config` (a platform bot's trust and flag diagnostics) and `env_host` (a fleet whose own overlay still tells its bot to `source ~/.env`). An exemption restores the class's Read rules and never its Edit rules. Any other key or name is a parse error: a typo in a knob that arms deny rules must not switch anything silently.

**What turning it on buys, and what it does not.** The rules gate Claude Code's own tool calls: the Read tool, and a Bash file command given a literal path. They do not stop `python3 -c "open(...)"`, a path the matcher cannot resolve (`$HOME/…`), or any script, hook, timer or MCP server, and every bot runs as one user. They reduce **accidental** reads; they are not confidentiality (#1408, #1606).

**What turning it off gives up:** nothing a running bot had before #1665. Off is the shipped default; `claudlobby config validate --runtime` reports `isolation_off` for the fleet.

**Rolling it out.** A composed deny binds on the bot's next tool call, with no restart in between, so arm **one** bot in an independent native canary and apply the reviewed Git update before driving a real turn and widening. Before arming, `claudlobby config validate` names every composed file (skill, resource, protocol, expertise) that tells the bot to `source ~/.env` or `. ~/.env`, which the `env` class denies; the variables are already in the session env, so drop the line. After arming, `claudlobby config validate --runtime` compares the bot's composed deny list with what the current install would compose and reports any class that falls short, including a bot that joined the host after the last update. Backout is `shared_config: false` followed by the same Git update, in force on the next tool call.

## Composition order (per bot)

The generator assembles `runtime/bots/<name>/CLAUDE.md` in this exact order:

1. **Expertise** — concatenated. First file's H1 titles the bot; subsequent files' H1s are stripped and bodies append.
2. **Voice overlay** — injected after the H1 line and the first blank line.
3. **Mission** — `## Fleet Mission` (from `fleet.mission`, plus the charter or a pointer to it) when set, then `## Mission` with `bots.<name>.mission`.
4. **Autonomous Runner** — `## Autonomous Runner — Your Continuous Job` section if `autonomous_runner:` is set.
5. **Scope** — `## Scope` section if `scope:` is set.
6. **Shared Documentation** — `## Shared Documentation` section when the fleet has a shared docs directory configured.
7. **Model strategy** — `## Model Strategy` section if `model_strategy:` is set.
8. **Org Structure** — the declared fleet manager, plus optional organizational reporting metadata, then the names that people gave the bots and the team (`display_name`), if any.
9. **System orientation** — `## System orientation`, the same short text on every bot: what the plane is, the doors a bot reads and writes through (only doors every role is granted), and `bot show` for what it has at hand (#2331). Fixed in `templates/claude.md.j2`; its size and its grants are pinned by `tests/test_system_orientation.py`.
10. **Dispatches framed as pasted text** — `## Dispatches framed as pasted text`, the verify-then-trust check for a framed dispatch, on every bot. Fixed in the template.
11. **Commands that need root** — `## Commands that need root`, on a worker only (a bot its fleet does not name as manager): the commands its settings deny and what to do when the deny refuses one (#2464). Fixed in the template; its size, its remedy's commands and its reach are pinned by `tests/test_worker_root_steps.py`.
12. **Team roster** — `## Fleet You Manage` table for managers (auto-generated from `teams`), then, for the fleet manager, `## Workstreams` and `## Projects` (when the fleet has projects).
13. **Resources** — `## Resources` section, each `library/resources/<name>.md` concatenated.
14. **Integrations** — `## Integrations` section: the guide of each connector, in the order of the names.
15. **Principles** — `## Principles` section.
16. **Permissions** — `## Permissions` section.
17. **Protocols** — `## Protocols` section.
18. **Guardrails** — `## Guardrails` section.
19. **Lessons** — `## Lessons` section.
20. **Post-actions** — `## Post-actions` section, followed by the effective `fleet-ops` guide body.

The result is a single CLAUDE.md you can read top-to-bottom. Each section's origin is obvious from the markdown headers.

In addition to CLAUDE.md, the generator produces:

- **bot.conf** — env vars sourced at startup (model flags, Telegram config, model strategy)
- **.mcp.json** — merged MCP server configs with env-var placeholders
- **.claude/settings.local.json** — memory dir, sibling isolation, tool permissions, sandbox config, hooks
- **access.json** — Telegram channel config (requireMention, DM policy, human allowlist)
- **\<bot\>.service / .plist** — systemd / launchd supervision units
- **.claude/skills/** — symlinked skill directories
- **mounts/** — symlinks to external host paths under `<bot-dir>/mounts/<name>`

## Manifest provenance (#1722)

Every `generate` records where this fleet's manifest came from, so a later
reader can tell whether the inputs moved under a running fleet.

- `<fleet runtime>/composed.json` — one per fleet, rewritten on every
  `generate`: the sha256 and presence of each compose input (`fleet.yaml`,
  `projects.yaml`, the `mission_file` when configured, the package
  `system.yaml`), the compose instant, and the fleet directory's git state
  (branch, commit, dirty, and whether a rebase or merge is in progress).
- `bot.conf` carries no provenance: `diff` compares it as exact text, and a hash
  of the whole manifest there would change every bot's file with any edit.

`doctor`'s `manifest-provenance` rung reads that record. It is **warn**-level: the
rung reports the state of a checkout claudlobby does not own.

## Validation rules

`claudlobby config validate` checks:

- **Hard fail** — bot's `expertise:` list is empty or references missing files
- **Hard fail** — `fleet.yaml` itself is invalid YAML or missing required keys
- **Hard fail** — `<<` stands more than once in one table of `fleet.yaml` or `projects.yaml`. A table may have it once: put the shared blocks into one list, from the last `<<` to the first, as in `<<: [*second, *first]`
- **Hard fail** — a bot’s selected runtime is unqualified on this host or cannot enforce the requested configuration (#2149)
- **Hard fail** — a bot lists a connector that needs its Claude account's connections, such as `gmail`, while its `account_connectors` is `false`
- **Hard fail** — a leftover `runtime:` key (bot or `defaults:`) whose value is not the bot's `agent_cli` (warn, `retired-key`, when it matches)
- **Warn** — bot references a `skill` / connector / `guardrail` / `protocol` / `resource` / `lesson` / `post_action` that doesn't exist (skipped during generate)
- **Warn** — the fleet's own copy of a shared skill lacks entries of the shared skill's `tool_grants`, `ask_grants` or `deny_grants` (`skill-grants`). The copy replaces the shared skill whole, so its bots do not get them from the skill
- **Hard fail** — a bot's `github` line names its login and another setting names one too, it names one for some owners alone, or the line can't be read. A token written there is refused, and the message doesn't repeat it
- **Warn** — the GitHub login of a `github` line lacks its key or one of the App's three values, its commits would have no name and email, or a rule in this computer's git settings sends GitHub addresses to SSH, where no key or App can sign in
- **Warn** — MCP fragment references an env var (`${FOO}`) that's not set in the current environment
- **Warn** — `voice:` path doesn't resolve
- **Warn** — a bot has no folder at a mount (`mount-left-out`): it leads out of the home folder or can't be followed, or something else stands at the link's place
- **Warn** — `telegram.token_env` env var not set
- **Warn** — `teams.<X>.workers` references a bot not defined in `bots:`
- **Warn** — `claudron_vault_path` is set but the `claudron` CLI is not on PATH, the path is not a full one, or it does not resolve to a vault
- **Warn** — `fleet.sweep.audit_types` names a type the `code-audit-sweep` skill does not run (`audit-type`): the line names the type that replaced a renamed name, or else the closest type when one is close, and no type when neither applies; `data-model` and its old name `data-model-audit` are named as a lens that runs only by hand
- **Warn** — a key that nothing reads, such as a misspelled one (`unknown-key`). The line names the place, the key and a close name when there is one, never the value; a key that is no plain name is shown cut. It also names a key that only a bot reads when it stands under `defaults:`, and a fleet key written outside `fleet:`. The removed field `bench` is left alone. Not checked: the names in maps such as `env` and `mounts`, what is inside one entry of the older `mcp` list, of `tools`, `external_paths`, `hooks` or `plugins.marketplaces`, the other keys of `scope`, the entries of `defaults.jobs`, and other top-level keys, which may hold a YAML anchor. A block kept only for its anchor belongs above `fleet:`, since under `fleet:` it is named
- **Warn** — any other key that stands more than once in one table of `fleet.yaml` or `projects.yaml` (`doubled-key`): only the last one counts. The line names the file, the lines, the place and the key, never the value; a key that is no plain name is shown cut

Generate proceeds through warnings. Pass `--strict` to make warnings errors (CI use).

`claudlobby --fleet <fleet> config explain fleet.manager` and
`claudlobby --fleet <fleet> config explain bot.model --bot <bot>` name the
declaration or built-in default that supplied supported scalar settings.
`config explain GITHUB_PAT --bot <bot>` uses the environment tier register.
These reads report source and set/unset state without printing values.
With `--bot`, an environment key includes what fleet.yaml gives that bot itself,
its `env:` and then its `secret_files:`, which win over the `.env` files; without
`--bot`, the row names the bots fleet.yaml sets it for. An empty value over a
real one reads `BLANKED`: written in a `.env` file it fails the command, written
in fleet.yaml it does not. A bot
field whose built-in default follows the bot's role, `remote_control` today,
reports `source: role_default` with `fleet.manager` as its declaration. Nested
merge fields such as `bot.env` are explicitly unsupported; `bot.env` is read
from the bot stanza itself and does not inherit `defaults.env`.

### Warning discipline

Warnings are advisory: `validate` and `generate` exit 0 on warnings alone, by design.

- **Every warning carries a category**, printed in front of it: `[env-empty] mcp/github requires GITHUB_PAT but it is SET BUT EMPTY …`. A category is a stable slug for a kind of finding. It is passed where the warning is raised, never derived from the message text, so rewording a warning never moves it to another category. The full list, each slug with a one-line meaning, is `WARNING_CATEGORIES` in `claudlobby/validator.py`. `validate` ends with a count by category, and `claudlobby host doctor`'s `fleet-yaml` rung prints that same line instead of a bare total.
- **A finding with one cause is one line.** Some causes reach every bot that inherits them: a key set under `defaults:`, a variable assigned (or missing) above the bot tier, or a fact about the host such as the `claudron` CLI, a vault path, or the operator gitconfig. Each is reported once, as `… — affects N bot(s): a, b, c, d (+K more)`. A finding caused by one bot's own declaration (its grants, its own stanza, its own `.env`) stays on that bot. Fixing a shared cause therefore cannot hide a separate one.
- **`--strict` is all-or-nothing**: any warning fails the run. It suits a fleet with no warnings at all.
- **`--warn-baseline FILE` is the gate for a fleet that has accepted some warnings.** Record the current categories once, then check later runs against them:

  ```bash
  claudlobby --fleet <fleet> config validate --warn-baseline <fleet-dir>/validate-baseline.json --write
  claudlobby --fleet <fleet> config validate --warn-baseline <fleet-dir>/validate-baseline.json
  ```

  The check exits 0 when no category grows, 4 when a category is new or has more warnings than the baseline recorded, and 6 when the baseline is absent or unreadable. A grown category is named, for example `new warning category: skill-missing (0 → 1)`. A category that shrinks or disappears never fails the check; rerun with `--write` to keep the lower count. An unreadable baseline is not an unchanged one. The file is a plain `{category: count}` JSON map. Scripted callers of the retired validation route must update their exit-code checks from 1/2 to 4/6.

## Example: minimal 2-bot fleet

```yaml
fleet:
  name: starter
  manager: lead
  service_prefix: com.example.starter
  telegram_group_chat_id: "-1001234567890"

  defaults:
    model: opus
    effort: xhigh
    guardrails: [no-push-main, no-destructive-git, pii-protection]
    protocols: [report-back, context-management, telegram-routing]

  teams:
    main:
      manager: lead
      workers: [eng-1]

  bots:
    lead:
      expertise: [orchestration]
      mission: "Run the fleet day-to-day; flag anything that needs the human within 5 minutes."
      skills: [dispatch, fleet-status, lifecycle, prs]
      connectors: [github, notion]
      protocols: [dispatch]
      telegram:
        handle: my_lead_bot
        token_env: TELEGRAM_TOKEN_LEAD
        require_mention: false

    eng-1:
      expertise: [software-engineering]
      mission: "Implement features and fix bugs. Branch + PR; tests pass before report-back."
      connectors: [github]
      telegram:
        handle: my_eng_1_bot
        token_env: TELEGRAM_TOKEN_ENG1
        require_mention: true
```


## `fleet.github.mention_allowlist`

Handles a bot may `@`-mention on GitHub. **Everything else is rewritten** —
`@name` becomes `` `name` `` — because the harm class is any `@word` that
happens to be a real account, which is unbounded (#1019).

```yaml
fleet:
  github:
    mention_allowlist:
      - acme-dev
```

Optional; **empty by default, and that default is deliberate**: no mention
notifies anyone until someone declares it in a manifest. Unioned across every
fleet on the host, since a handle worth notifying from one fleet is worth
notifying from all.

A composed **bot name always wins over this list** and cannot be allowlisted.
Without that, someone eventually adds a bot's name here meaning *our* bot and
silently re-arms the original bug.

### bots.<name>.claudna / fleet.defaults.claudna

```yaml
claudna:
  session_summary: true  # OPTIONAL strict bool; one background model call per sealed segment
  harvest: false        # OPTIONAL strict bool; summaries + unverified draft notes through claudron
  precompact_reflect: false  # OPTIONAL strict bool; clauDNA's capture prompt before a compaction
```

Bot fields override defaults field by field; null inherits. Unknown keys and string
booleans are refused. `harvest: true` implies summaries; combining it with explicit
`session_summary: false` is refused after merging. `CLAUDNA_STATE_DIR` always names
`$BOT_DIR/data/claudna`; `CLAUDNA_SESSION_SUMMARY` is always composed (`0` unless
summaries or harvest is armed), so unarmed bots export with reason `disabled`.
`CLAUDNA_HARVEST` is composed when harvest is explicitly set.
`CLAUDNA_PRECOMPACT_REFLECT` is always composed, `0` unless `precompact_reflect` arms it:
clauDNA's PreCompact hook otherwise refuses every other compaction until `/claudna:capture`
runs, and no one at a bot's pane runs it (#941). A vault-wired bot whose session loop
composes Claudron's own `hook pre-compact` entry still meets that hook's prompt on its first
compaction in a session; this knob does not reach it.

Harvest needs **Claudron >= 0.8.0 on the host first (PR 6a)**.
Move assignments of these variables out of `.env` tiers and `env:` into `claudna:`;
`claudna-env` warns because tier values are overridden by composition while bot
`env:` is emitted afterwards and overrides the mapping. The state-root invariant
remains reserved and is refused in `env:`/`secret_files:`.
`claudna_version` stays a separate flat field: it exports `CLAUDNA_VERSION` but
plugin startup still updates marketplace-latest. `CLAUDNA_TELEMETRY` is an operator
`env:` knob outside this mapping.

Arm one bot in an independent native canary (its own installation, data root and
labels), apply that with its own `claudlobby --root CANARY_DATA config apply`, and
inspect the next sealed segment's `session_summary` event. The job is on by default, every 15 minutes;
`SESSION_EXPORT_ENABLED=0` is its loud fleet-tier opt-out. Complete the
[old-root cutover](runbooks/claudna-state-dir-cutover.md) after 6b.
