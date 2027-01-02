# Environment Variables Reference

The compositor writes environment variables to each bot's `bot.conf`. These are sourced at startup by `claudlobby/_runtime_scripts/start-bot.sh` and available to all claudlobby/_runtime_scripts/ scripts, hooks, and skills.

## The env contract: names in git, values in `.env`

**An env var NAME is a contract and belongs in git. Only its VALUE is a secret and belongs in the
gitignored `.env`.** [The line a value is saved as](env-file-grammar.md) has one form.

This is the rule for every declaration surface in the shared package — `library/connectors/<name>/connector.yaml`
(`${GITHUB_PAT}`, `${NOTION_TOKEN}`), `library/tools/<name>/tool.yaml` (`env: [SIMPLEFIN_ACCESS_URL]`),
and `fleet.defaults.git_credentials`. All of those files are **tracked**, and they name variables
without ever holding a value.

The reason is that a name is what the compositor and validator must both agree on: `validate`
warns when a declared var is unset, `config validate --runtime` audits declarations against `.env` tiers, and a
reader needs to know what to provision. None of that works if names live only in an untracked file.
A value in a tracked file, by contrast, is a leaked credential.

So the split is:

| Lives in | Example | Tracked? |
|---|---|---|
| Declaration (the **name**) | `env: [MYORG_GITHUB_PAT]`, `${GITHUB_PAT}`, `git_credentials: {OrgA: ORGA_GITHUB_PAT}` | **yes** — `library/`, `fleet.yaml.example`, docs |
| Value | `MYORG_GITHUB_PAT=github_pat_xxxxxxxxxxxxxxxxxxxx` | **never** — `.env`, `local/` |

The one thing that is *not* obvious and is worth stating plainly: this holds for **fleet-specific
env var names too**. A name like `MYORG_GITHUB_PAT` is not fleet-specific data even if only
one fleet sets it — it is the interface. Reasoning from "anything credential-adjacent is secret" to
"the name goes in the overlay" is a natural inference and the wrong one.

## Bot Identity

| Variable | Source | Description |
|----------|--------|-------------|
| `BOT_ID` | `bots.<name>` key | Bot identifier (same as fleet.yaml key) |
| `BOT_NAME` | `bots.<name>.name` (defaults to key) | Bot name (defaults to BOT_ID) |
| `BOT_SERVICE` | Derived | systemd/launchd service name (e.g., `com.example.fleet.botname`) |
| `TMUX_SOCKET` | Derived | Per-bot tmux server socket name (`-L` argument) — equals `BOT_SERVICE`. One tmux server per bot, so one server's death drops only that bot. Peer scripts resolve it via `tmux_socket_for_bot()` (`claudlobby/_runtime_scripts/lib-common.sh`) |
| `BOT_LABEL` | Derived | Human-readable label for the service |
| `BOT_DIR` | Derived | Absolute path to the bot's runtime directory |
| `CLAUDLOBBY_AGENT_CLI` | `bots.<name>.agent_cli` | Selects the bot's agent CLI. Legacy profiles that omit it use `claude`. A blank or unsupported value leaves session attribution unknown. The validator still refuses `codex` pending #2149. |
| `CLAUDE_CODE_SESSION_ID` | Claude Code tool environment | A generated Claude caller's assignment deliveries and acceptances, linked and unlinked reports, messages (including a team opening) and replies carry the derived session UID. The ID must be a lowercase, hyphenated UUID. Missing or malformed IDs leave the session unknown. An operator does not inherit an ambient bot session. Retrying the same request preserves the first committed attribution (#2145). |
| `CODEX_SESSION_ID`, `CODEX_THREAD_ID` | Codex tool environment | For a declared Codex bot, derive the session from the canonical lowercase UUID in `CODEX_SESSION_ID`. If present, `CODEX_THREAD_ID` must match. A missing primary ID, malformed UUID, conflicting alias or runtime mismatch leaves attribution unknown. These values confer no authority. Replay retains the original attribution. |
| `CLAUDLOBBY_ROOT` | Detected | Absolute path to the claudlobby data root |
| `FLEET_ROOT` | Derived | The fleet's overlay folder, the one holding `fleet.yaml` |
| `CLAUDLOBBY_NATIVE_DIR`, `CLAUDLOBBY_LIBRARY_DIR`, `CLAUDLOBBY_CLI` | Derived | Where the packaged scripts, the packaged library and the CLI are |

## Fleet Context

| Variable | Source | Description |
|----------|--------|-------------|
| `FLEET_NAME` | `fleet.name` | Fleet identifier |
| `SERVICE_PREFIX` | `fleet.service_prefix` | Service name prefix for systemd/launchd units |
| `FLEET_STATE_PATH` | Derived | Path to `fleet-state.json` for atomic state updates |
| `MANAGER_TMUX` | `fleet.manager` | tmux session name of the fleet manager |
| `MANAGER_TMUX_SOCKET` | Derived | tmux socket (`BOT_SERVICE`) of this bot's manager, or its own socket when this bot is itself a manager. Used for cross-socket sends via `bot_tmux_send()` |
| `TMUX_TMPDIR` | Pinned constant | tmux's tmpdir (`/tmp`), pinned so every script's `tmux -L <socket>` resolves to the same server — drift here would silently spawn a duplicate server for the same socket name |
| `FLEET_MISSION_FILE` | `fleet.mission_file` | Absolute path to the fuller fleet charter file — emitted only when both `mission_file` and `mission` are set |
| `WORKSTREAM_MAX_ACTIVE` | `fleet.workstreams.max_active` | Cap on concurrently active workstreams in the fleet registry (default: 12) |
| `WORKSTREAM_LEASE_DAYS` | `fleet.workstreams.lease_days` | Workstream lease length in days before renewal is needed (default: 14) |

## The Host's Desktop

A bot session never reaches the host's desktop (#2332). On a host with a desktop, the user manager hands every unit the desktop session's display variables, so a browser opened from a bot session (a login CLI, an Artifact preview) put a window on the host's screen that outlived the command. `start-bot.sh` sets these three in the session's shell before the env tiers and `bot.conf` are read:

| Variable | Value | Why |
|----------|-------|-----|
| `DISPLAY` | unset | X clients need it to reach a display |
| `WAYLAND_DISPLAY` | empty | Unset, libwayland falls back to `$XDG_RUNTIME_DIR/wayland-0` and a Wayland client still reaches the desktop. Empty names no socket, and reads as no display to xdg-open and to Claude Code |
| `BROWSER` | `true` | xdg-open and the CLIs that honour it run `true` instead of a browser. Without it, xdg-open with no display falls back to a console browser |

Nothing composed into a bot needs a display: a headless render does not. A bot that does need one gets it explicitly, either for one command (`env DISPLAY=:0 WAYLAND_DISPLAY=wayland-0 <command>`, with the desktop's values from `systemctl --user show-environment`) or for its whole session, by declaring `DISPLAY`, `WAYLAND_DISPLAY` or `BROWSER` in its `fleet.yaml` `env:`, which `bot.conf` carries and which is read after the cut. A browser that does reach the desktop and runs for more than 15 minutes outside a render scope is reported by the fleet pulse (`browser_outside_render`).

## Telegram

| Variable | Source | Description |
|----------|--------|-------------|
| `TELEGRAM_GROUP_CHAT_ID` | `bots.<name>.telegram.chat_id` (falls back to `fleet.telegram_group_chat_id`) | Telegram group chat ID for posting |
| `TELEGRAM_TOKEN_ENV_NAME` | `bots.<name>.telegram.token_env` | Name of the env var holding the bot's Telegram token |
| `TELEGRAM_REQUIRE_MENTION` | `bots.<name>.telegram.require_mention` | Whether the bot requires @-mention to respond in groups |
| `TELEGRAM_BOT_HANDLE` | `bots.<name>.telegram.handle` | Bot's Telegram username (without @) |
| `TELEGRAM_STATE_DIR` | Derived | Path to the Telegram channel plugin state directory |

## Claude Code Flags

| Variable | Source | Description |
|----------|--------|-------------|
| `CLAUDE_FLAGS` | Multiple fields | Composed CLI flags string (--remote-control, --permission-mode, --model, --channels, etc.) |
| `CLAUDE_CONFIG_DIR` | `bots.<name>.account` | Claude config directory (set for a named account, and for `default` when its directory is not `~/.claude`) |
| `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION` | `bots.<name>.prompt_suggestions` | Whether to show prompt suggestions (true/false) |
| `DISABLE_AUTOUPDATER`, `DISABLE_ERROR_REPORTING`, `DISABLE_BUG_COMMAND`, `DISABLE_FEEDBACK_SURVEY`, `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY` | `bots.<name>.disable_nonessential_traffic` | When true (default), emits this granular RC-safe set to suppress the built-in auto-updater (claudlobby self-manages updates), Sentry error reporting, `/bug`, and the satisfaction survey. Deliberately **not** the `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` umbrella nor `DISABLE_TELEMETRY` — those also disable feature-flag evaluation and with it `--remote-control`, silently dropping channel replies (#533). Presence flags — a false override omits them, never `=0` |
| `STARTUP_PROMPT` | `bots.<name>.startup_prompt` | Initial prompt sent to bot on startup |
| `SESSION_RESUME_COMMAND` | `bots.<name>.env` | Command that restores the saved handoff in a fresh session (default: `/claudna:session resume --auto`; empty sends nothing) |
| `SESSION_HANDOFF_COMMAND` | `bots.<name>.env` | Command typed before a stop to save the handoff (default: `/claudna:session handoff --auto`) |

## Model Strategy

| Variable | Source | Description |
|----------|--------|-------------|
| `MODEL_STRATEGY_BASE` | `bots.<name>.model_strategy.base` | Base model for the bot |
| `MODEL_STRATEGY_ESCALATE_TO` | `bots.<name>.model_strategy.escalate_to` | Model to escalate to for complex tasks |
| `MODEL_STRATEGY_ESCALATE_WHEN` | `bots.<name>.model_strategy.escalate_when` | Condition for escalation |
| `MODEL_STRATEGY_COMPACT_WHEN` | `bots.<name>.model_strategy.compact_when` | Condition for context compaction |
| `MODEL_STRATEGY_EXPLORE` | `bots.<name>.model_strategy.explore` | Model override for Explore subagents |
| `MODEL_STRATEGY_PLAN` | `bots.<name>.model_strategy.plan` | Model override for Plan subagents |
| `MODEL_STRATEGY_GENERAL` | `bots.<name>.model_strategy.general` | Model override for general subagents |

## Observability

| Variable | Source | Description |
|----------|--------|-------------|
| `OBSERVABILITY_PULSE_INTERVAL` | `bots.<name>.observability.pulse_interval` | Seconds between heartbeat pulses (default: 300) |
| `OBSERVABILITY_ACTIVITY_STUCK_THRESHOLD` | `bots.<name>.observability.activity_stuck_threshold` | Seconds of inactivity before flagged stuck (default: 1800); from ten minutes on at least an hour, while the turn waits on a command the bot started |
| `OBSERVABILITY_PANE_STUCK_THRESHOLD` | `bots.<name>.env` | Seconds a bot must show no activity, with its last five pane lines unchanged between fleet pulse sweeps, before `pane_stuck` can fire (default 300). The first sweep establishes a reference; a tool call or the end of a turn starts the count again. A current idle marker, an empty prompt, a recent tool call or a busy pane suppresses the event, and so does a state with a name of its own: a held input box, a usage limit or `pane_unknown`. Set this in the fleet manifest so the value reaches the bot configuration. |
| `OBSERVABILITY_KEEPALIVE_SILENT_THRESHOLD` | `bots.<name>.env` (the `observability:` block does not compose it) | Seconds a live, supervised bot may go unwatched by keepalive before fleet-pulse names it in `keepalive_silent` (default: 600; `0` turns that alert off). keepalive reads it too: only a silence longer than this starts a new watch |
| `OBSERVABILITY_DISPATCH_DEADLINE` | composed into `bot.conf` from `bots.<name>.observability.dispatch_deadline`, the bot's resolved value (`system.yaml` floor, then fleet `defaults.observability`, then the bot's own) | Compatibility only: composed for every bot since #1481, and no current code reads it, so setting it in a `.env` tier changes nothing. Its value is the bot's resolved `dispatch_deadline` in seconds, or 86400 (24h) when no tier sets one; `0` composes as `0`. The live input is the field itself: `task assign` and `task reassign` without `--expected-by` freeze now plus the fleet manager's resolved `dispatch_deadline` once per request, and a retry keeps that deadline. `0`, or an explicit `--expected-by none`, means open-ended; `--expected-by <RFC3339>` sets the deadline directly |
| `RC_READY_TIMEOUT_S` | composed (`BootPolicy` -> `bot.conf`, derived from `host.boot.mcp_timeout_ms`); env override fallback (`start-bot.sh`) | Seconds `start-bot.sh` waits for the Telegram poller's `bridge_state=up` (session-scoped, #1530) before logging TIMEOUT and emitting the `rc_timeout` event. A bot known to have no Telegram token does not wait, nor does one whose window shows one of Claude's first-use screens: it logs that and emits the event at once. A bot declared to have none (`EXPECT_NO_TOKEN=1` in its `bot.conf`) counts as ready: it does not wait either, logs READY and raises no alert. Derived, not a flat default: `max(90, mcp_timeout_ms // 1000 + 20)` — 200 at the package's default `mcp_timeout_ms` (180000), so the ceiling can never be shorter than the MCP-startup timeout it waits on (F3). `bot.conf` is sourced before `start-bot.sh` reads this variable, so the composed value wins whenever the key is present; the bare `90` fallback fills in only for an un-regenerated `bot.conf` that predates the key (F4) |
| `CHANNEL_DECISION_WAIT_S` | env override (`lib-common.sh` `bridge_bringup_verify`) | Seconds bring-up waits, once the poller is up, for this session's Telegram plugin MCP log and Claude Code's channel decision in it, both together (default: 10). Where measured, the decision followed the server's connect by 0.1 to 0.3 s; no log or no decision within the wait logs `BRIDGE_UNVERIFIED`, which is not ready (#2423). A session whose log never comes takes the whole wait. Not composed from fleet.yaml |
| `KEEPALIVE_BOOT_GRACE_S` | env override (`lib-common.sh` `service_is_starting`) | Seconds a unit may stay mid-start before keepalive stops treating it as booting and restarts it, and fleet-pulse resumes alarming (default: 300). Budgets ONE phase — `ExecStart`, bounded by `RC_READY_TIMEOUT_S` and, in a fresh session, 30 s to find the saved handoff — so the composed boot stagger never eats it. Raise it only on a host where cold starts genuinely exceed it; the cap is what stops a wedged `start-bot.sh` suppressing the watchdog forever (#1002). Not composed from fleet.yaml |
| `KEEPALIVE_IDLE_PATTERNS`, `KEEPALIVE_BUSY_PATTERNS` | `bots.<name>.env` | Extra regular expressions, added to keepalive's own, that mark a pane idle or busy |
| `KEEPALIVE_UNKNOWN_THRESHOLD` | `bots.<name>.env` | Unrecognised pane states in a row before keepalive asks for investigation (default: 3) |
| `OBSERVABILITY_BRIDGE_HEAL` | `bots.<name>.observability.bridge_heal` | `1` lets keepalive restart a bot whose Telegram bridge is down (default: off) |
| `BRIDGE_HEAL_MAX_ATTEMPTS` | `bots.<name>.observability.bridge_heal_max_attempts` | Restarts before it escalates instead (default: 3) |
| `OBSERVABILITY_UNASSIGNED_CHECK` | `bots.<name>.observability.unassigned_check` | `1` flags a worker that reported and got no new work (default: off) |
| `OBSERVABILITY_UNASSIGNED_THRESHOLD`, `OBSERVABILITY_UNASSIGNED_MAX_AGE` | `bots.<name>.observability` | Seconds after the report before flagging (default: 7200), and the age at which flagging stops (default: 86400; `0` never stops) |

## Boot Admission

Composed from the package `host.boot` block (see
[`system-yaml-schema.md`](system-yaml-schema.md#hostboot--boot-admission-and-readiness-policy))
into every bot's `bot.conf` via `BootPolicy` (`claudlobby/boot.py`, #1573).
None of these are set through `bots.<name>.env` or hand-edited in a bot's
`bot.conf` — a hand-edit is overwritten on the next `generate`; the source of
truth is `system.yaml`'s `host.boot` block, host-scoped like `host.jobs`.

| Variable | Source | Description |
|----------|--------|-------------|
| `MCP_TIMEOUT` | composed (`host.boot.mcp_timeout_ms`, default 180000) | Exported to the session — the one `BootPolicy` key Claude Code itself reads out of the environment: its own MCP-server-startup timeout, in milliseconds |
| `BOOT_ADMISSION_SLOTS` | composed (`host.boot.admission_slots`, default `"auto"` -> `clamp((cpu_count or 1) // 4, 1, 4)`) | How many bots may run their MCP-startup phase at once. Composed into `bot.conf`, not an operator variable; inert until the PR that reads it |
| `BOOT_ADMISSION_WAIT_MAX_S` | composed (`host.boot.admission_wait_max_s`, default 1200) | Seconds a queued bot waits for an admission slot before giving up. Composed into `bot.conf`, not an operator variable; inert until the PR that reads it |
| `BOOT_PRIORITY` | composed (derived: 0 = manager, 1 = worker, from `fleet.manager_bots()`; not a `host.boot` key) | Admission-queue priority. Composed into `bot.conf`, not an operator variable; inert until the PR that reads it |
| `BOOT_PLUGIN_UPDATE_ONCE` | composed (`host.boot.plugin_update_once_per_boot`, default `true` -> `1`) | Read today by `plugin_ensure` (`lib-common.sh`): `1` gates `claude plugin update` to at most once per (boot epoch, plugin) rather than every start; installs are unaffected. `0`, or an un-regenerated `bot.conf` that predates the key, keeps the per-start update |

`BOOT_ADMISSION_SLOTS`, `BOOT_ADMISSION_WAIT_MAX_S` and `BOOT_PRIORITY` are
the three values PR A's admission gate does not yet exist to consume — they
compose into every `bot.conf` today so a later PR has one place both
supervisors already agree on, but nothing reads them back out until that gate
lands. `MCP_TIMEOUT` and `BOOT_PLUGIN_UPDATE_ONCE` are both live today.

## Host-Job Alert Routing

| Variable | Purpose |
|---|---|
| `CLAUDLOBBY_ALERT_MANAGER` | Bot ID that receives `[FLEET-ALERT]` / `[FLEET-NOTICE]` from **host-scoped** jobs. Declared in the **root** `.env`. |

A host job (`disk-monitor`, `host-health-check`, `notify-behind`, …) is host-scoped by
design and so passes no fleet. With nothing declared, the signal resolver falls through to a
cross-fleet glob that expands **lexically**, and the recipient becomes whichever fleet directory
sorts first — a choice nobody made, that a newly-added directory moves silently, and whose loss
the previous recipient cannot detect, because alerts stopping looks exactly like alerts not
firing (#1517).

Set this to the bot that should actually read host alerts:

```sh
# <root>/.env  — the ROOT tier, because a host job occupies the host/root scope
CLAUDLOBBY_ALERT_MANAGER=clog
```

Per the env contract above, the **name** is documented here and the **value** lives in the
gitignored `.env`. It deliberately does **not** live in `system.yaml`: that file is
package-owned and tracked, so a bot name there would commit a fleet-specific value *and* make
an accidental recipient look like a deliberate one to the next reader.

**Scope is the host tier only.** A per-fleet job (`fleet-pulse`, `creds-check`) passes its
fleet, resolves its own manager first, and is unaffected whether or not this is set.

**Undeclared is still supported and is now auditable.** With nothing declared the cross-fleet
fallback still runs — removing it would strand every host that has declared nothing — but it
emits an `alert_recipient_resolved` event naming the manager, the fleet it crossed into, and how
many fleets could have answered. The event is self-clearing: declare a recipient that resolves
and it goes quiet, so its presence in the ledger *is* the signal that a host still has an
undeclared one. A declaration that cannot be resolved (absent, or the same bot ID in two fleets)
falls back rather than dropping the alert, and says so loudly.

## Code-Audit Sweep

Emitted only into the `fleet.sweep.owner_bot`'s `bot.conf` (see `fleet.sweep` in the fleet.yaml schema reference) — the fleet-level nightly selector (`claudlobby/_runtime_scripts/code-audit-sweep.sh`) needs to resolve exactly one owner.

| Variable | Source | Description |
|----------|--------|-------------|
| `SWEEP_OWNER_BOT` | `fleet.sweep.owner_bot` | Bot ID whose session runs the audit (set only in this bot's own `bot.conf`) |
| `SWEEP_REPOS` | `fleet.sweep.repos` | Space-separated repo list to audit — falls back to the owner's `scope.repos` when `sweep.repos` is unset |
| `SWEEP_LABEL` | `fleet.sweep.label` | GitHub label used to track audit staleness (default: `auto-audit`) |
| `SWEEP_AUDIT_TYPES` | `fleet.sweep.audit_types` | Space-separated audit types rotated per run (default: `tech-debt`) |

## Briefing

Emitted into a bot that declares `bots.<name>.briefing`.

| Variable | Source | Description |
|----------|--------|-------------|
| `BRIEFING_SLOTS` | `briefing.slots` | Space-separated slots the bot is equipped for |
| `BRIEFING_SOURCES` | `briefing.sources` | Space-separated sources, when set |
| `BRIEFING_SECTIONS_<SLOT>` | `briefing.sections.<slot>` | Space-separated sections for that slot, when set |

## Projects

Emitted into **every** bot's `bot.conf` from `projects.yaml` — one pair per project — so any sprint/runner bot can resolve a working repo's closure bar locally (there is no "sprint owner" concept). `<SLUG>` is the uppercased project key.

| Variable | Source | Description |
|----------|--------|-------------|
| `PROJECT_TIER_<SLUG>` | `projects.<key>.validation.tier` | Validation/closure tier for the project (`auto` / `review` / `preview` / `human`) |
| `PROJECT_REPOS_<SLUG>` | `projects.<key>.repos` | Space-separated list of repos belonging to the project |

## Ecosystem

| Variable | Source | Description |
|----------|--------|-------------|
| `CLAUDNA_STATE_DIR` | composed, always `$BOT_DIR/data/claudna` (reserved: not settable in `env:`/`secret_files:`) | The bot's own clauDNA root — session store, harvest status, ops log, hook logs (#2145 F14); overrides any `.env` tier |
| `CLAUDNA_SESSION_SUMMARY` | composed, always: `0` unless `bots.<name>.claudna.session_summary` / `harvest` or `defaults.claudna.*` arms it | One summary per sealed segment; unarmed bots export `skipped: disabled` |
| `CLAUDNA_HARVEST` | `bots.<name>.claudna.harvest` / `defaults.claudna.harvest` | Summaries plus draft vault capture; needs Claudron >= 0.8.0 on the host first (PR 6a). Composed only when set; otherwise an `.env` value reaches the bot |
| `CLAUDNA_PRECOMPACT_REFLECT` | composed, always: `0` unless `bots.<name>.claudna.precompact_reflect` / `defaults.claudna.precompact_reflect` arms it | clauDNA's PreCompact capture prompt, which refuses every other compaction until `/claudna:capture` runs (#941) |
| `CLAUDRON_SESSION_LOOP` | composed, always | `1` when the bot's settings include Claudron's session-loop hooks, else `0` |
| `CLAUDLOBBY_PROJECTS` | `bots.<name>.projects` | Space-separated `name=clone-URL` pairs; `start-bot.sh` clones each missing copy |
| `CLAUDNA_VERSION` | `bots.<name>.claudna_version` | Exports the version hint; does not pin plugin installation |
| `CLAUDRON_VAULT_PATH` | `bots.<name>.claudron_vault_path` | Claudron vault root; the bot's `claudron` CLI resolves the vault from it (Claudron `documentation/specs/CLI_CONTRACT.md` §Environment) |
| `CLAUDOSSEUM_TENANT_ID` | `bots.<name>.claudosseum_tenant_id` | Claudosseum telemetry tenant ID |

## Opt-in Feature Flags

The switch registry (`claudlobby host doctor --switches`) names each carrier and
its arming line. Model-spending summaries and harvest now use the strict
`bots.<name>.claudna` / `defaults.claudna` mapping, not `env:`. Composition carries
those gates to the next session open. Runtime Plane hooks remain always on;
`PLANE_EMIT_DISABLED=1` is their silencer. Timer opt-outs are stamped into closed
unit environments, and a disabled job says so loudly.

| Variable | Consumer | Description |
|----------|----------|--------------|
| `PLANE_EMIT_ENABLED` | first-fleet setup, `fleet add`, `bot add` (`registry_emit.py`), the end of an update (`activation_identity.py`) | Not an off switch for a new team or bot: it needs its fleet's registry keyframe scan committed before it starts, because the plane's fleet and bot identities join to it. A `"0"` in a fleet's `.env` tiers, or exported in the command's environment, refuses before anything stops or starts, naming the value: first-fleet setup at the update's prepare stage, `fleet add` and `bot add` already at the plan. Unset an exported value, or remove the line from the `.env` file it names. Then run `host update continue` for first-fleet setup, or add the team or bot again. Set in a `.env` file once the update is approved, it no longer stops that update. For a team that is there already, a `"0"` turns off the scan at the end of an update: its recorded rows stay as they are, and `host update status` says `switched off`. Not a runtime door gate — every door is always on since F18 R1 |
| `PLANE_EMIT_DISABLED` | `claudlobby/_runtime_scripts/plane-emit.sh`, every hook, every fleet timer | `"1"` silences every plane door — the harness/test exemption, the one silencer. Opposite polarity from the other flags on this list. Set it in the fleet-tier `.env`: the composer carries the resolved value onto every fleet job unit (a timer sources no `.env`) and into `bot.conf`, so one line reaches all three. For a team that is there already, it also turns off the registry scan at the end of an update, as `PLANE_EMIT_ENABLED=0` does. Exported in the update command's environment, it also stops first-fleet setup at its prepare stage, before it stops or starts anything, because the registry scan that setup needs would not run; unset it, then run `host update continue` |
| `SPINDOWN_RECEIPT_ENABLED` | `claudlobby/_runtime_scripts/spin-down-bot.sh` | An opt-**OUT** since chunk N: the `bot_teardown_started` receipt is written unless this is exactly `"0"` (it is the one record that survives a `--purge`) |
| `CLAUDLOBBY_MCP_PROBE_ENABLED` | `claudlobby config validate` / `generate` (`mcp_packages.py`) | `"1"` in the fleet-tier `.env` arms the NETWORK half of the MCP package check: each declared fragment's package is resolved by running the exact argv the fragment would run. Off by default — a compose must not depend on an external registry being up. The offline half (is the package version-pinned?) is unconditional and needs no flag. Findings are always WARNINGS; a probe that cannot answer says `could NOT check` and is never read as a pass (#1058) |
| `CLAUDLOBBY_MCP_PROBE_TIMEOUT_S` | `claudlobby config validate` (`mcp_packages.py`) | Per-package bound on that probe, default `60`. A probe that exceeds it yields `could NOT check`, never `missing` — measured: a real package took >120s to fetch on a loaded host |

## Plugins

| Variable | Source | Description |
|----------|--------|-------------|
| `CLAUDE_CODE_SYNC_PLUGIN_INSTALL` | `fleet.plugins.startup_policy` | `1` when the bot has required plugins and the policy is `manage` (the default) |
| `FLEET_PLUGIN_STARTUP_POLICY` | `fleet.plugins.startup_policy` | Set only when the policy is `verify-existing` |
| `FLEET_PLUGINS_REQUIRED` | default plugins, `fleet.plugins.additional` and the bot's channel plugins | Space-separated required plugins (`name@marketplace`) |
| `FLEET_PLUGINS_MARKETPLACES` | `fleet.plugins.marketplaces` | Space-separated `name=type:repo` pairs (e.g. `mymarket=github:MyOrg/my-plugins`) |

## Git

| Variable | Source | Description |
|----------|--------|-------------|
| `GIT_CONFIG_GLOBAL` | The login of a `github` line, `git_credentials` or `github_app` (fleet or bot) | Path to the composed `<bot_dir>/.gitconfig` that routes git credentials per GitHub org and/or through the GitHub App helper. Emitted when the bot declares one of them, other than this computer's sign-in alone, or has `projects`. The composed file `include`s the operator's `~/.gitconfig` before its own logins; App mode with `slug`+`bot_user_id` overrides the commit identity AFTER the include. See [`fleet-yaml-schema.md`](fleet-yaml-schema.md#fleetdefaultsgit_credentials--botsnamegit_credentials) |
| `GITHUB_APP_ID` / `GITHUB_APP_INSTALLATION_ID` / `GITHUB_APP_PRIVATE_KEY_PATH` | `github_app`, a `github` line with the login `app`, or `connectors: [github-app]` | The three App-auth inputs (the fleet `.env`, or a bot's own; `claudlobby --fleet TEAM connector link github --existing` saves them, and `claudlobby host github-app setup` prints them). Consumed at USE time by `claudlobby/_runtime_scripts/git-credential-github-app` — never resolved into the boot env (F9). Nothing stores the token it mints: each git connection asks for a new one (#3399, 1c) |
| `ISSUE_INTAKE_TEAM_APP` | composed when the bot's `github_app` has a `slug` | The team's App as `<slug>[bot]`. The issue intake counts its issues as the team's own, beside the accounts that a person lists in `ISSUE_INTAKE_TRUSTED_AUTHORS`. A key can't have this name |

Two operational notes:

**Adding `git_credentials` needs a restart, not a reload.** `bot.conf` is sourced once when the
pane is created, so a live session keeps whatever `GIT_CONFIG_GLOBAL` it started with (usually
none). `claudlobby/_runtime_scripts/reload-fleet.sh` deliberately does not restart, so waiting for the daily reload leaves
a composed `.gitconfig` that nothing points at.

**A `403` here has two causes that look identical.** Either the routing is not active (no
`GIT_CONFIG_GLOBAL` in the session) or the token itself is invalid. To tell them apart, `POST
/git/refs` with an existing ref: a valid token returns `422 Reference already exists`, an invalid
one returns `403`.

Note the consequence of `GIT_CONFIG_GLOBAL`: inside a bot session, `git config --global` writes to
the **composed** file, not `~/.gitconfig` — and the composed file is regenerated, so such a write is
lost on the next `claudlobby generate`. Change credential routing in `fleet.yaml`, not with
`git config`.

## Bot-Specific Env

Any key-value pairs in `bots.<name>.env` are exported directly:

```yaml
bots:
  my-bot:
    env:
      MY_CUSTOM_VAR: "value"
      DATABASE_URL: "${NEON_CONNECTION_STRING}"
```

These are emitted as `export MY_CUSTOM_VAR="value"` in `bot.conf`. `config validate` refuses a few names, here and
in `secret_files:`, and names the bot and the key: `CLAUDLOBBY_ROOT`, `CLAUDLOBBY_NATIVE_DIR` and `CLAUDNA_STATE_DIR`,
names that start with `PUBLIC_WRITE_GUARD_` or `GH_MENTION_`, for a team with projects names that start with `PROJECT_TIER_` or `PROJECT_REPOS_`, and
for a bot that has the public-write guard [those that it needs](fleet-yaml-schema.md#botsnamepublic_write_guard--fleetdefaultspublic_write_guard).

### Bot-Specific Secret Files

`bots.<name>.secret_files` is the fleet-relative-path sibling of `env:` — it maps an env var name
to a secret file's path *inside the fleet overlay* (service-account keys, credential files) rather
than a literal value:

```yaml
bots:
  my-bot:
    secret_files:
      GOOGLE_SERVICE_ACCOUNT_JSON: secrets/my-bot-service-account.json
```

Composes into `bot.conf` as `export GOOGLE_SERVICE_ACCOUNT_JSON="$FLEET_ROOT/secrets/my-bot-service-account.json"`
— fleet-relative and anchored on `$FLEET_ROOT` so the path is derived rather than hand-typed
absolute; an absolute or `~`-relative value, or one containing `..`, is rejected at `generate`. See
[`fleet-yaml-schema.md`](fleet-yaml-schema.md#botsnamesecret_files).
