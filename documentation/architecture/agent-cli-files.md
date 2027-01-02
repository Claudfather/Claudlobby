# Bot files by runtime

The fleet selects `agent_cli` per bot. An omitted selector inherits the fleet default, which is Claude Code for an existing manifest. Role, equipment, library overlays and grants resolve before the selected provider renders its files. Adding a runtime means implementing that translation and its launch checks in the provider registry. Task identity, the tmux sender and the Plane stay shared.

`config_staging.render_native_files(paths)` previews the files, modes, links and outstanding requirements for each bot without writing them. Codex remains private and the public updater refuses activation. A held setting needs a qualified implementation before that profile can run. A malformed or ambiguous translation stops rendering.

## What a worker needs

The managed worker path checks the executable on the service PATH and its
`codex-code-mode-host` against the qualified build for the host OS. The helper
lives beside the standalone CLI. For the Mac package with an executable in
`CodexCLI.app/Contents/MacOS`, it lives in the package’s `bin` directory. A standalone
CLI can sign in and display a conversation even if its first tool call will fail.
Keep the matching files together. An unqualified pair or an unsupported inherited
setting blocks publication. This release has no qualified pairs yet.

The first profile is a channel-less worker without MCP, with an explicit model
and effort. Launch and readiness both reject MCP server definitions in the
private home or project for that profile. Check both locations when removing a
server. The operator reviews the actual bot folder and all three hooks in Codex.
Only the exact reviewed hooks and the retained session can establish readiness.
The updater owns neither sign-in credentials nor the decision to trust a folder.

For an unattended software update, the updater compares the private Codex
`config.toml` with its last reviewed contents and mode. A change to trust or
file permissions requires review. The record identifies the bot and file and
keeps only a fingerprint of the settings. Claude's automatic consent and
plugin edits apply only to Claude accounts. The managed Codex `hooks.json`
is a separate output checked on restart.

## Preview a fleet

Use `claudlobby --fleet F config bots` to see each bot’s resolved CLI. For trusted
authored inputs, run `claudlobby --fleet F config validate --render`. The command
renders in memory and reports the instruction file and its UTF-8 size, settings,
skill bundles, copied file counts and executable tools. With `--json`, read
`data.render` even on a validation conflict. A failed render for one bot leaves
the other results visible. The `render_scope` field is `project` before
installation. A `managed` preview also renders the bot service files.

A Codex declaration still returns a validation conflict. The preview grants no
trust or permissions and creates no update request. Inspect installed files
separately with `config validate --runtime`.

## File ownership

Paths are relative to the bot's own runtime directory. The private Codex home is outside that directory, under the fleet state directory at `codex/<bot_id>/`.

| Purpose | Claude Code | Codex |
| --- | --- | --- |
| Operating instructions | `CLAUDE.md` | `AGENTS.md` at the launch root |
| Callable skill and resources | `.claude/skills/<name>/SKILL.md` and siblings, invoked as `/name` | `.agents/skills/<name>/SKILL.md` and siblings, invoked as `$name` |
| Project configuration | `.claude/settings.local.json` | `.codex/config.toml` with model, effort, compaction, terminal and policy settings |
| Task commands | Role-specific shell permissions | `.codex/rules/claudlobby.rules` in the project preview, with explicit decisions for admission, assignment, delivery, acceptance and completion |
| MCP instances | `.mcp.json` and settings permissions | One `mcp_servers` table per resolved instance in the project TOML |
| Event handlers | Hook entries in Claude settings | Private `hooks.json` for session capture, input receipts and denial of Codex terminal tools on both roles |
| Commands and assets | `.cli/bin/claudlobby`, `tools/`, `mounts/` | Same installed CLI link, executable scripts, support files and declared mount links |
| Supervision | `bot.conf`, native service and plist | Same identity, socket, host policy and unit formats. The provider supplies Codex arguments |
| Mutable state | Account and session state remain private | Preserve the home's `config.toml`, authentication, trust decisions and session history. Provision the home privately before launch |

Each private Codex bot launches at the bot directory and passes `project_root_markers=[]` to keep parent project discovery outside that root. The preview flags `AGENTS.override.md` in the bot directory and either native instruction file in the private home. Resolve those conflicts before launching. The launcher preserves the files and checks again before accepting input. A nested project or worktree launch still needs separate qualification.

Current `config diff --bot` compares the selected bot directory and its exact managed hook path. The fleet selector includes each declared bot and its managed hooks. Both use the committed provider selection even if the operator has edited the manifest since publication.

The runtime audit compares the selected bot's declared guidance, skills, tools, project settings and hooks with disk. Content and mode differences have separate remedies by file category. The audit reports `native_runtime_unqualified` until supervised execution, grants and isolation have been qualified. It never interprets a Claude permission as evidence of an effective Codex permission.

Each private Codex bot checks the managed hook definitions before launch. On first use, review `SessionStart`, `UserPromptSubmit` and `PreToolUse` in the bot's native `/hooks` screen. Readiness and original-session resume require native trust for the exact bot root and a current, enabled review of each command and its matcher. Changing a command or matcher requires another review. The compositor leaves those reviews to Codex. The readback requires Python 3.11 or `tomli`.

The interactive CLI can offer its own thread and worktree tools even when the bot has no connectors. The managed `PreToolUse` command denies calls in the `mcp__codex_tui__` namespace. The tools can still appear in the catalog. The compositor reserves the server names `codex_tui` and `codex-tui` so a configured connector cannot share this namespace. Qualification still requires live refusal evidence and protection if the hook fails.

The compositor defines `claudlobby_read_only` in the project TOML. The launcher selects it before a fresh or resumed session loads the trusted project. Both host profiles disable networking for sandboxed commands. On Linux, ordinary commands can read the platform minimum and the bot’s `AGENTS.md`, `.agents/skills` and `tools`. The launcher also grants read access to the exact Codex binary for its sandbox restart. Neither the bot's `.env` nor other bots' files are included.

Mac activation remains gated. The Mac profile explicitly denies shared temporary paths, the installation data root outside the bot folder and the bot's `.env`. With these denials, the installed Codex build also restricts the approved CLI command. Do not copy the Linux profile to a Mac. Its platform defaults would expose shared temporary files.

Startup and readiness reject missing or altered rules, a competing legacy sandbox setting, a conflicting private definition or a private profile selector. The updater leaves the operator's file untouched.

Test reads and writes separately on the target host. A command sandbox does not constrain a separately launched MCP server. Each server must check the caller and current grant at the time of use. Claude and Codex use the same installed Claudlobby CLI for task operations and message delivery. That CLI owns the request, the ordinary tmux attempt and the receipt check. The preview intersects the role’s CLI grants with the resolved allows. A denial or approval requirement closes that operation. An unrecognized shell restriction closes all five. Native command prefixes can authorize execution outside the sandbox. Explicit file denials can also prevent a matching command from running. Activation stays on hold until both command behavior and file isolation qualify together. Keep direct shell access to peer files and shared state restricted.

Codex preview refuses two shipped connectors. Sentry needs an organization-specific URL with an inspection filter and a custom authorization scheme. PostHog’s launcher passes credentials in an argument. Rendering stops for that bot so the operator can see the unsupported connector before publication.

A managed bundle replaces its old contents. Rebuilding the project TOML drops removed servers. The updater must never claim a whole Codex home or the entire project `.codex/` directory. Switching providers on a running installation still needs a migration that accounts for the previous provider's files and trust.

## Bot fields

| Resolved fields | Claude Code | Codex preview and remaining requirements |
| --- | --- | --- |
| `agent_cli`, `bot_id`, `name`, `role`, `reports_to`, `manages`, `scope` | Bot identity, role, hierarchy and service | Same identity, reporting structure and scope. Coordinator execution remains held |
| `mission`, `expertise`, `voice`, `guardrails`, `protocols`, `principles`, `resources`, `lessons`, `post_actions` | Instruction sections | Same selected sections with provider-specific paths and command forms. Reject over-budget guidance |
| `display_name`, `made_from` | Display label and source template | Preserve the same metadata without changing the bot ID |
| `system_defaults`, `bot_attached_equipment`, `retired_keys`, `env_refusal` | Resolve defaults and origins, diagnose retired keys | Same resolution and source checks. These fields describe composition |
| `skills`, `skill_overrides` | Bundles and native overrides | Bundle bytes and executable modes, path-specific on/off switches. Other overrides, fork routing and actual discovery need qualification |
| `tools`, `mounts`, `projects`, `external_paths` | Scripts, links, project metadata and access declarations | Same tool bundles and link targets. Project checkout, external access and enforcement remain held |
| `account_connectors` | Disable implicit account connections when false | Hold an explicit selection until the account behavior can be enforced |
| `connectors` | Instructions, server definitions and connector launcher | Preserve stdio argv, cwd and credential references or fixed HTTP endpoint and header references. Native connection and identity remain held |
| `permissions`, `tool_permissions`, `isolation`, `sandbox` | Layered grants, denials, sibling isolation and sandbox | Same resolved grants bound to the declared server inventory. Denial wins over ask and allow. Command rules and independent read/write boundaries remain held |
| `permission_mode`, `dangerously_skip_permissions`, `skip_auto_permission_prompt`, `skip_dangerous_mode_permission_prompt` | CLI modes and first-run prompts | Read-only preview with approvals set to never. Claude bypasses confer no Codex privilege or trust. Explicit modes need review |
| `account`, `credential_sources`, `git_credentials`, `github_app`, `env`, `secret_files` | Account selection, runtime inputs and Git identity | Separate home per bot. Account mapping, secret injection and Git authentication remain held. Credentials stay outside generated files |
| `model`, `effort`, `auto_compact_window` | Model flags and compaction settings | Codex model and reasoning effort, token limit when numeric. Auto leaves the native limit unset. Verify effective choices in a session |
| `model_strategy`, `extra_flags`, `startup_prompt`, `brief_on_start` | Strategy, launch flags and startup actions | Hold for native equivalents. No raw Claude flags are forwarded |
| `prefers_reduced_motion`, `preferred_notif_channel`, `spinner_tips_enabled`, `disable_nonessential_traffic`, `prompt_suggestions` | Settings and environment | Map animations, disabled notifications, startup tooltips, analytics and feedback. Other channels and suggestions remain held. These preferences do not enforce network isolation |
| `hooks`, `heavy_slot`, `public_write_guard` | Fleet handlers and optional guards | Input receipt and session capture only. Hold required handlers until trusted and observed, including blocking behavior |
| `observability`, `briefing`, `autonomous_runner` | Host thresholds, briefing and scheduled work | Same host thresholds, deadlines and briefing parameters. Scheduling, tool telemetry and unattended actions require qualification |
| `channels`, `telegram`, `remote_control` | Channel plugins and remote access | Channel-less roles only. Set `remote_control: false` for a private manager because the fleet default enables it. Hold transport features and leave channel access files alone |
| `claudna`, `claudna_version`, `claudron_vault_path`, `claudron_session_loop`, `claudosseum_tenant_id` | Ecosystem bindings | Hold for the respective released native contracts, including summaries, harvest and handoff |

## Fleet fields

| Resolved fields | Shared use | Codex boundary |
| --- | --- | --- |
| `unknown_keys`, `overruled_connectors` | Manifest diagnostics | Preserve warnings from the common configuration reader |
| `doubled_keys`, `doubled_merges` | Duplicate declarations in YAML | Both runtimes warn about repeated keys and reject repeated merge keys before publication |
| `name`, `display_name`, `service_prefix`, `manager`, `teams`, `bots` | Fleet identity, unit labels, reporting lines and selection | Each bot gets its own directory and provider |
| `defaults`, `system_defaults` | Inheritance and opt-outs | Resolve before rendering, including per-bot overrides |
| `mission`, `mission_file`, `workstreams`, `projects`, `projects_derived` | Shared mission, leases and project validation tiers | Keep mission ownership and the shared host policy in place |
| `accounts`, `plugins` | Account inventory and required integrations | No implicit cross-provider sign-in or plugin installation. Hold unqualified bindings |
| `telegram_group_chat_id`, `human_telegram_id` | Human routing references | Channel delivery and authorization remain held |
| `sweep`, `fleet_pulse`, `external_hosts` | Host jobs, thresholds and inventory | Preserve host ownership and sweep selection. Scheduling and cross-host reach remain separate from bot configuration |
