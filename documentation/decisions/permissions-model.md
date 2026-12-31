---
title: Claude Code Permissions Model — Compositor Reference
type: decision
status: shipped
owner: chris
created: 2026-05-18
tags: [permissions, settings, composer, security]
---

# Claude Code Permissions Model — Compositor Reference

Reference for how `claudlobby`'s smart-permissions compositor generates each bot's `settings.local.json`. Originated as pre-implementation research; the design below shipped in `claudlobby/composer.py` (MCP tool contracts, skill patterns, Telegram channel auto-include, `bash_allow`) and is kept here as the durable syntax reference plus a record of what was and wasn't adopted.

Sources: Claude Code official documentation, `~/.claude/settings.json` reference implementation, `claudlobby/composer.py`.

---

## Permission Pattern Syntax

Claude Code supports these pattern formats in `permissions.allow`, `permissions.ask` and `permissions.deny`:

### Plain tool names

Match any invocation of the tool, regardless of arguments.

```
Read
Write
Edit
Bash
Glob
Grep
WebFetch
WebSearch
Agent
```

`Bash` alone is equivalent to `Bash(*)` — matches all Bash commands.

### Bash command patterns

`Bash(<pattern>)` — glob-style matching against the command string.

```
Bash(git *)        — matches "git commit -m ..." but NOT "gitk"
Bash(git commit *) — matches "git commit" with any args
Bash(git * main)   — matches "git checkout main", "git merge main"
Bash(* install)    — matches any command ending with " install"
Bash(ls*)          — matches "ls -la" AND "lsof" (no space = no word boundary)
Bash(ls *)         — matches "ls -la" but NOT "lsof" (space enforces boundary)
```

**Important behaviors:**

- `:*` suffix is equivalent to trailing ` *`, so `Bash(git:*)` = `Bash(git *)`
- **Compound commands** (`&&`, `||`, `;`, `|`) — each subcommand is matched independently. A rule matching `safe-cmd *` does NOT allow `safe-cmd && dangerous-cmd`.
- **Process wrappers** are transparently stripped before matching: `timeout`, `time`, `nice`, `nohup`, `stdbuf`, bare `xargs`. But `docker exec`, `npm run`, `devbox run` are NOT stripped — include them explicitly if needed.
- When a compound command is approved interactively ("Yes, don't ask again"), Claude saves a separate rule for each subcommand (up to 5 per compound).

### MCP tool patterns

Format: `mcp__<server-name>__<tool-name>`

```
mcp__github__search_code            — specific tool
mcp__github__get_pull_request       — specific tool
mcp__puppeteer                      — all tools from server (server-level wildcard)
mcp__puppeteer__*                   — equivalent server-level wildcard
```

The server name comes from the key in `.mcp.json`'s `mcpServers` object. For multi-instance MCP (e.g., `gws` with `personal` and `work` instances), the instance name is part of the server name:

```
mcp__gws-personal__search_gmail_messages
mcp__gws-work__search_gmail_messages
```

**Plugin tools** use the plugin's namespaced server name:

```
mcp__plugin_telegram_telegram__reply
mcp__plugin_telegram_telegram__edit_message
```

**Claude.ai built-in MCP** uses `mcp__claude_ai_<ServiceName>__<tool>`:

```
mcp__claude_ai_Google_Calendar__list_events
mcp__claude_ai_Google_Drive__read_file_content
```

### Skill patterns

```
Skill(lifecycle)     — match the skill by name
Skill(lifecycle:*)   — match the skill and all sub-skills
```

Both forms are needed for a skill to work without prompting. The compositor should emit both for each skill.

### Subagent patterns

```
Agent(Explore)
Agent(Plan)
Agent(my-custom-agent)
```

### Read/Edit path-scoped patterns

Gitignore-style path matching:

```
Read(.env)                — relative to current directory (also matches at any depth)
Edit(/src/**/*.ts)        — relative to project root (leading / = project-relative)
Read(~/Documents/*)       — relative to home directory
Read(//Users/alice/file)  — absolute filesystem path (double-slash prefix)
```

**Gotcha:** `Edit(.env)` and `Edit(**/.env)` are equivalent — both match at any depth.

**Symlink behavior differs between allow and deny:**
- **Allow rules:** apply only when BOTH symlink path AND target match
- **Deny rules:** apply when EITHER symlink path OR target matches (more restrictive, safer)

**What a Read/Edit deny reaches, measured (#1408).** It blocks the Read and Edit tools, and the file commands Claude Code recognizes in Bash when the path is **literal**: `cat <denied path>` was refused (#1408), so were `ls` and `wc -l` on a live host (2026-09-27), and the Claude Code docs list `head`, `tail`, `sed`, `tee` and redirection targets the same way (documented, not measured here). It does **not** block an interpreter that opens the file itself (`python3 -c "open(...)"`, `node`, `perl`), or a path the matcher cannot resolve (`$HOME/…`, `${HOME}/…`): both were measured past a correctly formed `//`-anchored deny. A script, hook, timer or MCP server is a process, not a tool call, and no rule reaches it. So a deny reduces **accidental** reads and is not confidentiality. The OS-level lever is `sandbox.filesystem.denyRead`, which needs `sandbox.enabled: true` (off by default, #1667). An earlier version of this line said a deny does not block `cat .env` at all; #1408 measured the opposite for a literal path.

### WebFetch domain patterns

```
WebFetch(domain:example.com)  — restrict to a specific domain
```

### PowerShell patterns (Windows)

Same syntax as Bash: `PowerShell(Get-ChildItem *)`, `PowerShell(Remove-Item *)`.

---

## Allow/Deny Precedence Rules

**Evaluation order: deny → ask → allow. First match wins.**

1. If a **deny** rule matches → tool is blocked, regardless of allow rules
2. If an **ask** rule matches → user is prompted, even if allow rules would permit
3. If an **allow** rule matches → tool executes without prompting
4. If nothing matches → user is prompted (interactive) or denied (headless)

**Deny always wins.** There is no way to override a deny rule with an allow rule at the same scope. This is the key design constraint for the compositor: put broad allows at the base, and let deny rules carve out restrictions.

The compositor composes a skill's or integration's `ask_grants` into `permissions.ask`, so a matching call prompts in every permission mode, auto included, even where an allow rule also matches. The fleet drops one by naming the same rule, in exact text, under `tool_permissions.allow`; a broader allow rule, or another library item's `tool_grants`, does not. A skill's or integration's `deny_grants` are appended to `permissions.deny`: a matching call is refused in every permission mode, and no allow rule overrides it.

---

## Headless Mode Behavior

When Claude Code runs headless (e.g., via `-p` flag, tmux session with no terminal, systemd service) and encounters a tool not in the allow list:

- **No terminal available → the process hangs.** It waits indefinitely for interactive approval that can never come.
- This is the core problem the compositor feature solves. Every tool a bot might use must be pre-allowed in `settings.local.json`.
- With `--dangerously-skip-permissions`: all tools auto-allowed (except removals targeting `/` or `~`).

**Auto mode behaviors** ([Claude Code permission modes](https://code.claude.com/docs/en/permission-modes)):
- Broad allow rules that grant arbitrary code execution are dropped while a session is in auto mode, and restored when it leaves: blanket `Bash` or `Bash(*)` and `PowerShell(*)`; wildcarded interpreters such as `Bash(python *)`; a wrapper followed only by a wildcard, such as `Bash(timeout *)`; shell rules that start with a wildcard, such as `Bash(* --version)`; some wildcarded paths, such as `Bash($HOME/bin/*)`; package-manager run commands; `Agent` allow rules; and `Monitor` allow rules. Narrow rules like `Bash(npm test)` stay in effect. The calls those rules covered go to the classifier instead: the composed files do not change, what Claude Code applies does.
- The classifier sees the conversation and the pending action, not grants recorded elsewhere such as `claudlobby task permission`. By default it blocks production deploys and migrations, mass deletion on cloud storage, granting repository permissions, force pushes and irreversibly destroying files that existed before the session, so an action a human allowed through core can still be refused.
- After the classifier blocks 3 actions in a row, a terminal session shows a prompt with a two-minute countdown; if nobody answers, the action is blocked and Claude keeps working. A further prompt in that run of blocks, and the prompt after 20 blocks in a session, wait for an answer, which stops a bot nobody watches. In terminal sessions, blocks count as in a row even when allowed calls run between them. The thresholds are not configurable. A `-p` run without a permission prompt tool has nothing to fall back to: the action does not run and Claude keeps working.
- When auto mode is unavailable to the session (a settings file such as managed `permissions.disableAutoMode`, an unsupported model, or Anthropic turning it off on its side), `--permission-mode auto` does not fail: the session starts in the prompting (manual) mode instead. A managed `disableAutoMode` that reaches a running session also moves it out of auto mode (Claude Code v2.1.251 and later).
- Ask rules (`permissions.ask`, composed from `ask_grants`), `AskUserQuestion` and MCP tools that require user interaction still prompt in auto mode. A recognized removal of a critical path shows a two-minute countdown in the terminal and is then denied (Claude Code v2.1.281 and later); after three such prompts time out in a session, further ones are denied at once. Deny rules refuse before the classifier sees the call.
- Classifier requests count toward token usage on accounts that use the Claude API, on Enterprise plans and on third-party providers.
- The first team template (`examples/teams/revenue-web-app`) sets `permission_mode: auto`: under `default`, its bots stopped on approval prompts nobody could see, for an ordinary file rewrite and a read-only compound command. Auto mode drops the engineer's composed `Bash` and `Bash(python *)` and every bot's `Agent` allow rule, and at least the package-running part of the engineer's `Bash(npx *)` and `Bash(npm *)`, so those calls are judged by the classifier.
- The `examples/teams/local-project` template, which browser first-team setup uses, also sets `permission_mode: auto` for the same reason. Every bot takes only the folder rules (`local-project`), so no role expertise grants a general shell, git or `gh` command (composition still adds narrow allows for Claudlobby's own task, assignment and workstream commands, and those that skills and guardrails declare, including `gh pr list` for the lead): `software-engineering`'s `allow_all` would compose blanket `Bash`, `Edit` and `Write`, and `orchestration` and `code-review` would compose `Bash(git *)` and `Bash(gh *)`, which match any git or GitHub CLI call, pushes and merges included. File edits are allowed only inside the approved project folder; git, other `gh`, subagent, web, install and test calls are judged by the classifier. No deny rule covers package installs or outside messages, and of the pushes only those to `main` or `master` and forced ones are refused (Push denies, below): everything else waits on a configured connection and the owner's approval in the bots' instructions, the `no-push-main`, `task-scoped-effects` and `confirm-before-send` guardrails, and the classifier. The reviewer keeps its `Edit`, `Write` and `NotebookEdit` denies.
- The `examples/teams/project-team` template keeps the same shape for a git project: auto mode, only the `project-team` rules, and no `Bash(git *)` or `Bash(gh *)` allow, so every git call that no deny rule refuses is judged by the classifier. The lead and the engineer may edit their own copies (`Edit(./projects/**)`); the reviewer keeps its `Edit`, `Write` and `NotebookEdit` denies. The fleet manager has one narrow shell allow, `Bash(claudlobby --json project merge *)`, from `library/expertise/project-team-lead.md`, which the loader gives to the manager and to no other bot: that command checks the owner's approval of the exact commit itself, so the allow grants no merge the owner has not approved. Every bot denies `Bash(gh auth *)` and reading or editing `~/.config/gh/**`, so the GitHub sign-in on the computer stays the owner's. For any bot with `projects`, composition also denies editing a project's shared repository, shell commands that name it, and the git commands that move `main` or turn off its push guard directly; every bot but the lead is also denied `project merge`. These are guards against mistakes, not a wall between bots: every bot runs as the same account, so a bot set on getting around them still can.
- The other ready-made teams for a git project (`examples/teams/product-engineering`, `data-platform`, `platform-upkeep`, `online-store`) follow `project-team`, with three differences. Each bot's own `tool_permissions` match its `role:` (the role itself grants and denies nothing): an `engineer` may edit its own copy (`Edit(./projects/**)`), a `reviewer` or `adviser` denies `Edit`, `Write` and `NotebookEdit`. The lead denies `Edit(./projects/**)`, on its own entry, so the deny does not follow a changed manager; the written rule does. An `adviser` is told it is neither engineer nor reviewer and never gives the approving review. The `specialist-team*.md` and `job-*.md` files grant nothing.
- `examples/teams/chief-of-staff` is one bot without a project, in auto mode. It has no expertise from `project-team`, no merge allow, no file tool that writes (`Edit`, `Write` and `NotebookEdit` are denied), no scheduling tool (`CronCreate`, `ScheduleWakeup`) and no `message send`: it only replies; `Bash(gh auth *)` and the computer's GitHub sign-in files are denied as in the other teams. Its expertise grants nothing.

**The `--dangerously-skip-permissions` flag:**
- Enables `bypassPermissions` mode for the session
- Disables ALL permission prompts and safety checks
- Tool calls execute immediately
- **Exception:** filesystem root (`/`) and home (`~`) removals still prompt as a circuit breaker
- Cannot be enabled mid-session — requires restart with the flag
- Equivalent: `--permission-mode bypassPermissions`

---

## MCP Tool Pattern Format

The exact naming convention for MCP tool permissions:

```
mcp__<server-key>__<tool-name>
```

Where:
- `<server-key>` = the key from `mcpServers` in `.mcp.json` (e.g., `github`, `notion`, `gws-personal`)
- `<tool-name>` = the tool name as exposed by the MCP server's `tools/list` response

**For the compositor, this means:**

1. The MCP fragment's `_permissions_contract.tools` lists raw tool names (e.g., `search_code`)
2. The compositor resolves the server key from the fragment name + instance:
   - Default instance: `mcp__{fragment_name}__{tool}`
   - Named instance: `mcp__{fragment_name}-{instance}__{tool}`
3. Generate one pattern per tool per instance

**Example resolution:**

```
Fragment: github.json, instances: [default]
Contract tools: [search_code, get_issue, create_pull_request]
Output: mcp__github__search_code, mcp__github__get_issue, mcp__github__create_pull_request

Fragment: gws.json, instances: [personal, work]
Contract tools: [search_gmail_messages, get_events]
Output: mcp__gws-personal__search_gmail_messages, mcp__gws-personal__get_events,
        mcp__gws-work__search_gmail_messages, mcp__gws-work__get_events
```

**Shipped emission shapes.** In `_resolve_mcp_permissions` the per-tool enumeration above is compressed to a single `mcp__<server>__*` wildcard per instance when the whole contract is grantable (compact, and new server tools don't go stale). When the contract declares `read_only_tools`, the wildcard is never emitted for that server: the compositor emits exact per-tool patterns for the read-only subset and nothing else.

### Read-Only MCP Contracts

Data-plane servers whose writes are real-world mutations (Shopify catalog, Printify orders) must not inherit the dev-tool wildcard posture. For these, the service splits its tools. A shipped service does it in one list, in `library/connectors/<name>/connector.yaml`, and its guide's grants come from `read_only`:

```yaml
server:
  tools:
    read_only: [listProducts, getOrder]
    ask: [createProduct, updateProduct]
```

A fleet's own service still says it in two files that must mirror each other: `_permissions_contract` in `library/mcp/<name>.json` (`tools` for all of them, `read_only_tools` for the reads) and `tool_grants` in `library/integrations/<name>.md`.

- **Reads compose automatically.** Every bot that attaches the server gets exact `mcp__<server>__<tool>` allows for the read set (per instance), so headless workers never wedge on a safe-read permission prompt.
- **Writes always prompt.** No library-derived path may cover them, enforced twice: the guide's `tool_grants` must mirror the read-only set exactly (a wildcard, write-tool, or missing-read entry fails composition with a directional error), and a union-layer assert re-checks the accumulated allow list — so a skill/expertise/guardrail grant covering a write of a split server also fails composition. A `read_only_tools` entry absent from `tools` fails too (typo/rename protection).
- **Operator escape hatch.** A bot that genuinely needs an unattended write gets it explicitly in fleet.yaml: `tool_permissions: {allow: ["mcp__shopify__createProduct"]}` (per-bot, or fleet-wide via `defaults.tool_permissions.allow`). Operator-declared and auditable — never a library default; this layer is appended after the union-layer assert, deliberately exempt.

Declaration paths, summarized: a shipped service's read/write **facts** and its composed **auto-grants** are one list, `server.tools`; a fleet's own service has the facts in `_permissions_contract` and the auto-grants in `tool_grants` (kept mirror-equal by the compose-time gates); **exceptions** live in fleet.yaml `tool_permissions.allow`.

---

## Skill Pattern Format

Each skill needs two patterns:

```
Skill(<name>)      — matches direct invocation
Skill(<name>:*)    — matches sub-skill invocations (e.g., /skill:sub-command)
```

The compositor takes the bot's effective skills: those declared, `fleet-ops`, `briefing` when the bot has a briefing schedule, role defaults (`status` for managers) unless switched off, and the ones its protocols and integrations require. For each skill entry, emit both patterns.

For folder-expanded skills (e.g., `skills/` which expands to all skills under a directory), the compositor must resolve the leaf names and emit patterns for each.

---

## Bash Command Patterns

For the compositor's expertise-based `bash_allow` feature:

```yaml
permissions:
  bash_allow: [git, gh, npm, npx, pip, python, make, docker, curl]
```

Generates:

```json
["Bash(git *)", "Bash(gh *)", "Bash(npm *)", "Bash(npx *)", ...]
```

**Important:** use `Bash(cmd *)` (with space) to enforce word boundaries. `Bash(git*)` would also match `gitk`, `github-cli`, etc.

**Consider also allowing common subcommand patterns:**

```
Bash(cd *)
Bash(ls *)
Bash(cat *)
Bash(head *)
Bash(tail *)
Bash(wc *)
Bash(which *)
Bash(test *)
Bash(mkdir *)
Bash(cp *)
Bash(mv *)
Bash(touch *)
Bash(chmod *)
Bash(pwd *)
Bash(diff *)
Bash(find *)
Bash(grep *)
Bash(lsof *)
```

These are the patterns from the current global settings.json. A "base" set that every bot gets.

### Workers' privilege denies (role-keyed)

`compose_settings_local()` adds `WORKER_SUDO_DENY` to every worker's deny list: `Bash(NAME *)`, `Bash(/usr/bin/NAME *)` and `Bash(/bin/NAME *)` for each of `sudo`, `sudoedit`, `su`, `pkexec`, `doas` and `run0`. The role test is `fleet.manager_bots()`, so the fleet manager gets none of them, even alone in its fleet. A trailing ` *` also matches the bare command, and `Bash(sudo *)` does not match `sudoedit`, hence one rule per name.

The deny gates the session's own tool calls. Claude Code checks every subcommand, including one in a subshell or `$(…)`, and looks past a leading assignment and its built-in wrappers (`timeout`, `nice`, `nohup`, `stdbuf`, `command`, `time`, `xargs`). It cannot see `bash -c '…'`, a script, an interpreter, an unresolvable expansion, a link to the program under another name, or a session that edits its own settings file, while the OS user keeps its sudo rights (`library/guardrails/permissions-are-not-a-control.md`). Measured on Claude Code 2.1.309, it also misses `sudo`, `doas` or `pkexec` running a command behind `env`, `setsid`, `ionice` or `watch` (`env sudo ls`), and a relative path to one that runs a command (`./bin/sudo ls`). It is a guard rail; a separate OS user without sudo is the wall (#1606).

A refused call tells the worker only that permission was denied, so the same role test composes `## Commands that need root` into every worker's `CLAUDE.md` (`templates/claude.md.j2`). It names the denied commands and the remedy, `assignment block` naming the command and why it needs root (with no assignment, `fleet reports submit --status blocked`), and forbids taking the routes above instead. Every worker pays for it on every turn and a manager pays nothing, which is why it is a template section on the deny's own role test rather than a guardrail every bot composes. `tests/test_worker_root_steps.py` pins its size, its remedy's commands, and that it reaches exactly the bots the deny reaches.

Claude Code checks the rules against the command a PreToolUse hook hands back, not the one typed, so a hook that rewrites a command must not move a word a composed rule keys on out of first place. The heavy-slot hook never looks past a privilege runner, and `tests/test_heavy_slot_compose.py` checks it against every Bash deny the compositor writes for a worker. The hook still puts its wrapper in front of the other runners it looks past and of the heavy tool itself, so a deny an operator adds for one of those (`Bash(pip install *)` in `tool_permissions.deny`) does not see a command the hook rewrites (measured on 2.1.309). The compositor writes no such deny.

### Push denies (guardrails)

`no-push-main` and `no-destructive-git` carry `permissions.deny` rules, and every bot composes both pages unless its team sets `system_defaults.guardrails: false`. The rules refuse `git push` to `main` or `master` and a forced push (`--force`, `-f`, `--force-with-lease`, `--mirror`, `+branch`), also behind `git -C DIR` and `git -c KEY=VALUE`. A person's yes in the chat lifts no deny: the person runs that push in their own terminal.

They read the command's text, like every Bash rule: `bash -c`, a script, an interpreter, and a `git push` that names no branch while `main` is checked out are not seen. Branch protection on the server covers those. Behind `git -C DIR` or `git -c KEY=VALUE` a rule can also match another git command whose text names such a push, a commit message for one: write the message to a file and use `git commit -F FILE`.

A team that needs such a push puts a page of the same name without the `permissions:` header into its own library.

---

## Path-Scoped Patterns

Used for sibling bot isolation (deny reading or editing other bots' dirs):

```json
{
  "deny": [
    "Read(//home/user/claudlobby/local/fleet/runtime/bots/sibling-a/**)",
    "Edit(//home/user/claudlobby/local/fleet/runtime/bots/sibling-a/**)"
  ]
}
```

**Current compositor behavior** (from `compose_settings_local()`), Layer 0:

```python
for sibling in siblings:
    sibling_dir = str(paths.bot_runtime(sibling))
    deny_patterns.extend((f"Read(/{sibling_dir}/**)", f"Edit(/{sibling_dir}/**)"))
```

`sibling_dir` is absolute, so each rule is `//`-anchored: a single leading slash anchors at the settings source and names a path that never exists (#1312). There is no `Write(...)` rule: Claude Code never consults one, and the Edit rule covers every file-editing tool (#873).

### Layer 0b — shared-config isolation (opt-in, #1665)

Layer 0 names a sibling's bot dir, and most cross-bot content is not there. A transcript is written under the shared config dir (`<config>/projects/<cwd-slug>/`), beside the shared prompt history, the OAuth credential and the account config; the `.env` tiers and the install's code sit elsewhere again. With `isolation.shared_config: true` on a bot (`fleet-yaml-schema.md`, `isolation`), `claudlobby/isolation.py` adds deny rules for eight classes: other bots' transcripts, `history.jsonl`, `.credentials.json`, the account config, every `.env` tier (the bot's own included) with the keys that are files, Edit on the install's code, other bots' Telegram state dirs, and Edit on the shared settings surfaces.

- **Keyed on the bot's name**, not its path, where a move would change the path: `<config>/projects/<slug(root)>*-runtime-bots-<name>/**` and its `-*` subdirectory form, and `<root>/**/runtime/bots/<name>/.env*`. A path-keyed rule leaves a moved bot's new home open until the next host update recomposes every fleet, and that update then drops the rule on its old one.
- **Per bot, never a blanket `projects/**`.** Deny always wins, and a `!` negation cannot reach a `//`-anchored rule, so "everything but mine" cannot be written. The same fact means no deny list covers sessions nobody can name in advance (the operator's own, harness runs); only a separate config dir does (#932, #1606).
- **The bound is the one stated above**: Claude's own tools, literal paths. On a single-operator host that covers the likely failure, an accidental read, and nothing more. Every rule's documentation says so, and nothing that composes these rules may call them confidentiality.
- **Opt-in**, registered in `switches.py`: a composed deny binds on the next tool call with no restart, and the next host update would carry a default-on rule set onto every bot with no canary.

For OS-level isolation, `sandbox.filesystem.denyRead`/`denyWrite` paths (merged from all scopes, not replaced) are the lever, and they need `sandbox.enabled: true`.

---

## Programmatic Generation Considerations

### Settings file merging

**Precedence (highest to lowest):**
1. Managed settings (enterprise, cannot be overridden)
2. Command-line arguments (temporary session)
3. `.claude/settings.local.json` (project-local, gitignored) ← **compositor writes here**
4. `.claude/settings.json` (project-shared, committed)
5. `~/.claude/settings.json` (user-global)

**Array merging rules:**
- **Permission arrays (`allow`, `deny`):** **merged (unioned) across all scopes**, NOT replaced. A tool is allowed if *any* scope allows it; a tool is denied if *any* scope denies it, and **deny wins** over any allow in any scope. Verified empirically — P0-S2 spike ([#644](https://github.com/Claudfather/Claudlobby/issues/644), 2026-07-18): with one marker allowed only in `~/.claude/settings.json` and a *different* marker allowed only in `.claude/settings.local.json`, **both** executed; and a marker denied in `~/.claude/settings.json` stayed blocked even when `.claude/settings.local.json` defined its own (different, non-empty) deny block. Consistent with Claude Code's official permission docs (`code.claude.com/docs/en/permissions.md`): rules from all settings scopes are combined, and deny is evaluated before allow across the merged set.
- **Sandbox path arrays** (`filesystem.allowWrite`, `denyWrite`, `denyRead`): **merged** across all scopes.

> **Workspace-trust caveat (the real gotcha).** The union above only holds on a **trusted** workspace. Project-scoped permission entries in `.claude/settings.local.json` (and `.claude/settings.json`) are **ignored entirely until the workspace is trusted** — Claude Code logs `Ignoring N permissions.allow entry from .claude/settings.local.json: this workspace has not been trusted` and drops them. Trust is recorded as `projects["<abs-path>"].hasTrustDialogAccepted: true` in `<CLAUDE_CONFIG_DIR>/.claude.json`. On an **untrusted** workspace the local allow list vanishes and only the global (`~/.claude`) allows apply — which can *masquerade* as "local replaces global" but is actually "local ignored." Any per-bot `CLAUDE_CONFIG_DIR` migration must seed this trust key, or the composed `settings.local.json` silently no-ops (cf. [#638](https://github.com/Claudfather/Claudlobby/issues/638), which seeds `enabledMcpjsonServers` trust into checkouts for the same reason). The #644 P4 real-boot gate (`harness/freshbox-boot-gate.sh`) seeds this trust key **before first contact** and proves it is load-bearing: a control boot with the trust seed stripped logs `Ignoring N permissions.allow entries from .claude/settings.local.json: this workspace has not been trusted` and every composed (non-base) grant goes inert — the default-allowed base tools (`Read`/`Grep`/`Glob`) still work, so the boot can still complete, which is why the gate asserts on the advisory (and the loss of a gated `Bash` grant), not on completion.

**Implication for the compositor.** Because permission arrays union, a composed `settings.local.json` allow list does **not** have to duplicate the global `~/.claude/settings.json` allows for correctness — global allows carry through. (This is why the fleet works today: the composed per-bot list unions with the shared global.) Self-containment is therefore a **goal of the [#644](https://github.com/Claudfather/Claudlobby/issues/644) epic — retire the hand-accumulated shared global by moving every setting into each bot's own `CLAUDE_CONFIG_DIR`, where that dir's `settings.json` becomes the bot's "global" scope** — not a correctness constraint imposed by a replace semantic. The union also makes the epic's **gradual per-bot retirement safe**: removing an allow from the shared global does not strip a bot whose own composed settings still list it, and vice versa — there is no all-or-nothing cutover cliff.

### Current compositor output

`compose_settings_local()` currently generates:

```json
{
  "autoMemoryDirectory": "<bot_dir>/memory",
  "permissions": {
    "deny": [
      "Read(/<sibling_dir>/**)",
      "Edit(/<sibling_dir>/**)"
    ],
    "ask": [
      "<rule>"
    ],
    "allow": [
      "<tool or rule>"
    ]
  },
  "sandbox": { ... },
  "hooks": { ... }
}
```

`<sibling_dir>` is absolute, so those two rules begin `//`. `deny` also holds, for every bot, narrow denies for operator-only commands (`bot remove`, `fleet move`, `host job run`, `host repos pull`, `host channels approve`, `host owner`, `host github`, `task permission approve|decline|revoke`) and for two places that belong to the computer, `state/left/` and `state/keys/.github/`; workers also get the sudo denies, a bot with `projects` the git-project rules, and a bot with shared-config isolation those rules, besides what guardrails, expertise and `tool_permissions.deny` add. A non-empty `allow` also gets `Read`, `Grep` and `Glob`, except any that `tool_permissions.deny` names.

`ask` is written only when a rule survives, so a bot with none keeps the same file. It holds the `ask_grants` of the bot's skills and integrations, less any rule the fleet names in exact text under `tool_permissions.allow`; the same skills' and integrations' `deny_grants` are appended to `deny`.

> **Fixed since** (#481): see [Implementation Status](#implementation-status), item 2. The paragraph below records the old behaviour.

**Issue with current pattern format:** The compositor appends `(**)` to tool names from `bot.tools.allow/deny`:

```python
permissions["allow"] = [f"{tool}(**)" for tool in bot.tools.allow]
```

This is incorrect for plain tool names. `Read(**)` is not the same as `Read` — the former is a path-scoped pattern. For tools without path semantics (Bash, Agent, WebFetch), the `(**)` suffix is meaningless noise. The compositor should emit:

- Plain tool names for non-path tools: `Bash`, `Agent`, `WebFetch`
- Path-scoped only where meaningful: `Read(/path/**)`, `Edit(/path/**)`
- Bash patterns for command restrictions: `Bash(git *)`

### Hook matcher syntax

Hooks use a similar but distinct pattern language:

```json
{
  "matcher": "Bash",           // tool name
  "matcher": "Write|Edit",     // pipe-separated alternation
  "matcher": "mcp__github__.*" // regex (must match full tool name)
}
```

The `if` field (v2.1.85+) supports permission-rule syntax for finer filtering:

```json
{
  "matcher": "Bash",
  "hooks": [{
    "if": "Bash(git *)",
    "type": "command",
    "command": "check-git-policy.sh"
  }]
}
```

### Schema reference

JSON Schema for Claude Code settings is published at:
`https://json.schemastore.org/claude-code-settings.json`

---

## Reference: Current settings.json Patterns (Categorized)

Extracted from `~/.claude/settings.json` on the fleet host.

### Base tools (9)

```
Bash
Edit
Glob
Grep
Read
WebFetch
WebSearch
Write
```

### Bash command patterns (21)

```
Bash(cat *)
Bash(chmod *)
Bash(cp *)
Bash(curl *)
Bash(diff *)
Bash(find *)
Bash(gh *)
Bash(git *)
Bash(grep *)
Bash(head *)
Bash(ls *)
Bash(lsof *)
Bash(mkdir *)
Bash(mv *)
Bash(pwd *)
Bash(tail *)
Bash(test *)
Bash(touch *)
Bash(wc *)
Bash(which *)
```

### Skill patterns (14 = 7 skills x 2)

```
Skill(session-resume)
Skill(session-resume:*)
Skill(docs-review)
Skill(docs-review:*)
Skill(frontend-performance-audit)
Skill(frontend-performance-audit:*)
Skill(product-enhance)
Skill(product-enhance:*)
Skill(security-audit)
Skill(security-audit:*)
Skill(session-handoff)
Skill(session-handoff:*)
Skill(tech-debt)
Skill(tech-debt:*)
```

### MCP tools by server

**claude_ai_Google_Calendar** (8):
`list_events`, `create_event`, `delete_event`, `find_meeting_times`, `find_my_free_time`, `get_event`, `list_calendars`, `respond_to_event`, `update_event`

**claude_ai_Gmail** (5):
`search_messages`, `read_message`, `read_thread`, `create_draft`, `get_profile`, `list_drafts`, `list_labels`

**notion** (18):
`API-query-data-source`, `API-retrieve-a-database`, `API-retrieve-a-page`, `API-retrieve-a-page-property`, `API-post-search`, `API-post-page`, `API-patch-page`, `API-get-block-children`, `API-retrieve-a-block`, `API-update-a-block`, `API-delete-a-block`, `API-patch-block-children`, `API-create-a-comment`, `API-retrieve-a-comment`, `API-get-self`, `API-get-user`, `API-get-users`, `API-move-page`, `API-create-a-data-source`, `API-retrieve-a-data-source`, `API-update-a-data-source`, `API-list-data-source-templates`

**github** (25):
`search_code`, `search_issues`, `search_repositories`, `search_users`, `get_file_contents`, `get_issue`, `get_pull_request`, `get_pull_request_comments`, `get_pull_request_files`, `get_pull_request_reviews`, `get_pull_request_status`, `list_commits`, `list_issues`, `list_pull_requests`, `create_branch`, `create_issue`, `create_or_update_file`, `create_pull_request`, `create_pull_request_review`, `create_repository`, `fork_repository`, `push_files`, `add_issue_comment`, `update_issue`, `update_pull_request_branch`, `merge_pull_request`

**homeassistant** (11):
`call_service_tool`, `domain_summary_tool`, `entity_action`, `get_entity`, `get_error_log`, `get_history`, `get_version`, `list_automations`, `list_entities`, `restart_ha`, `search_entities_tool`, `system_overview`

**docker** (16):
`list_containers`, `list_images`, `list_networks`, `list_volumes`, `fetch_container_logs`, `start_container`, `stop_container`, `create_container`, `remove_container`, `recreate_container`, `run_container`, `build_image`, `pull_image`, `push_image`, `remove_image`, `create_network`, `remove_network`, `create_volume`, `remove_volume`

**plugin_telegram_telegram** (4):
`reply`, `edit_message`, `react`, `download_attachment`

**gws-personal** (22):
`search_gmail_messages`, `get_gmail_message_content`, `get_gmail_messages_content_batch`, `get_gmail_thread_content`, `get_gmail_threads_content_batch`, `get_gmail_attachment_content`, `draft_gmail_message`, `send_gmail_message`, `list_gmail_labels`, `list_gmail_filters`, `manage_gmail_label`, `manage_gmail_filter`, `modify_gmail_message_labels`, `batch_modify_gmail_message_labels`, `get_events`, `manage_event`, `list_calendars`, `create_calendar`, `query_freebusy`, `manage_focus_time`, `manage_out_of_office`, `start_google_auth`

**gws-work** (22 — same tool set as gws-personal):
Same 22 tools, namespaced under `mcp__gws-work__`.

**slack** (11):
`channels_list`, `conversations_add_message`, `conversations_history`, `conversations_mark`, `conversations_replies`, `conversations_search_messages`, `conversations_unreads`, `usergroups_create`, `usergroups_list`, `usergroups_me`, `usergroups_update`, `usergroups_users_update`, `users_search`

**granola** (5):
`get_meeting_transcript`, `get_meetings`, `list_meeting_folders`, `list_meetings`, `query_granola_meetings`

**spotify** (5):
`SpotifyGetInfo`, `SpotifyPlayback`, `SpotifyPlaylist`, `SpotifyQueue`, `SpotifySearch`

---

## Implementation Status

1. **Shipped (rationale corrected).** `settings.local.json` is emitted with the bot's full resolved allow list. The original rationale — that the list *had* to be self-contained because local `allow` **replaces** global — was wrong: permission arrays **union** across scopes (see [Settings file merging](#settings-file-merging)), so global allows do carry through on a trusted workspace. A complete per-bot list remains the right target, but as the #644 self-containment goal (retire the shared global into each bot's own `CLAUDE_CONFIG_DIR`), not because of a replace semantic.

2. **Shipped.** The `f"{tool}(**)"` bug this doc flagged is fixed on **both** the allow and deny sides — plain tool names now emit as-is on each (`claudlobby/composer.py`'s `deny_patterns.append(tool)` for bot-level `tool_permissions.deny`, mirroring the allow-side fix). Landed alongside the rest of this doc's original correction, commit `5b51a0a` (#481, 2026-07-06); `composer.py` carries no `(**)` string anywhere as of this writing.

3. **Shipped.** MCP tool contracts are the primary mechanism: every shipped server lists its tools under `server.tools` in its `connector.yaml` (a fleet's own under `_permissions_contract`), and the compositor resolves instance-qualified patterns from it.

4. **Shipped.** Skill patterns emit both `Skill(name)` and `Skill(name:*)` forms.

5. **Shipped.** Telegram plugin tools auto-include when `bot.telegram.handle` is set. `bash_allow` (the expertise-driven Bash pattern feature) is used by essentially every expertise file.

6. **Not separately verified** — sandbox path merge behavior is a Claude Code platform fact, not compositor-specific; treat as still accurate.

7. **Shipped.** Sibling isolation emits a `Read` and an `Edit` rule per sibling (#873), both `//`-anchored (#1312). There is no `Write` rule, because Claude Code never consults one and `Edit` covers every file-editing tool. Layer 0b (#1665, opt-in) extends the named paths past bot dirs; see Path-Scoped Patterns.

8. **Shipped.** Skills and integrations may declare `ask_grants` and `deny_grants` beside `tool_grants` (#2476). `ask_grants` compose into `permissions.ask`, so a matching call prompts in every permission mode, auto included, and the ask rule wins over an allow rule that also matches; the fleet grants one by naming the same rule, in exact text, under `tool_permissions.allow`, and the compositor then drops it from `permissions.ask`. `deny_grants` are appended to `permissions.deny`. A rule matches the command's text, so it stops the plain form of a call and not every way of making it (another client, an absolute path, `bash <script>`); do not present one as the only gate on a change.
