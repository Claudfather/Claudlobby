# Project Mission — Claudlobby

## What this project is

Claudlobby is a framework for running a fleet of always-on agent-CLI bots — Claude Code today, Codex through its execution adapter (#2149) — on a single Linux or macOS host. Each bot has its own persona, configured tools, isolated state, and a distinct identity. Teams can use Telegram or operate without a messaging channel. A manager bot orchestrates workers via tmux dispatch; workers report back through the `claudlobby` CLI, which records each report in the plane, the host's local record of the fleet's work.

The name is the metaphor: a COD lobby. Bots can gather in a shared room, the manager assigns missions, workers execute and report back. It's a coordination layer for a squad.

## What it's becoming

The reference runtime for operating agent-CLI bots in production. Bots install clauDNA via marketplace plugin, get distinct GitHub App identities, query Claudron before tasks and write findings after, and optionally emit telemetry to Claudosseum. The framework stays local-first. A fleet runs and records its work on the operator's hardware. Selected runtimes, provider sign-ins, repository access, and the optional hosted browser entry have their own service dependencies. The hosted Claudosseum arena is optional.

## North star

A team of distinct specialist agents can carry an ongoing responsibility on hardware its owner controls. It picks work that advances the mission, closes it at the rigor each project declares, and leaves a record the owner can understand and return to across sessions.

*(The "run → run toward something" extension was ratified by the fleet owner on 2026-07-06 with the goal-aware-fleet plan — `documentation/plans/2026-07-06-goal-aware-fleet-portfolio.md`, decision forks F1–F6 locked. Those locks also satisfy this document's approval gate for the associated dispatch and lifecycle changes.)*

*(The agent-CLI scope — "Claudlobby composes and supervises agent CLIs — Claude Code today, Codex through #2149; a further CLI enters by its own ratified fork" — was ratified by the fleet owner on 2026-10-05 as fork F18 (a) of the runtime-neutral observability epic (#2145; [FORK-LOCK F18](https://github.com/Claudfather/Claudlobby/pull/2144#issuecomment-6000050806)), recorded in `documentation/decisions/2026-10-05-f18-agent-cli-runtimes.md`. It amends this document's Claude-Code-only lines ("What this project is", "What it's becoming" and the LLM-provider non-goal): Codex is admitted by name, the model stays each CLI's concern, and there is no LLM-provider abstraction beneath the CLI.)*

## Guiding principles

- **Local-first execution and records.** Claudlobby runs on the operator's computer. The chosen agent CLI and integrations determine what external services the team uses.
- **Distinct identities.** Each bot has its own persona, identity and isolated state. Configure channel and repository identities when the team uses those services.
- **Reliable orchestration over flashy orchestration.** tmux dispatch is unsexy and works. Telegram-based dispatch drops messages. Use the reliable channel for control, the visible channel for reporting.
- **Manager-worker pattern as the default.** One bot listens, others activate on demand. Scales naturally from 2 bots to a dozen without architectural changes.
- **Ecosystem-aware.** Claudlobby bots know clauDNA, Claudron, and Claudosseum exist. They install clauDNA, query and write to Claudron, optionally emit to Claudosseum. They aren't generic Claude Code processes — they're citizens of the ecosystem.
- **Bootstrap as a first-class operation.** Adding a new bot should be one command that handles every layer: directory scaffold, native supervision, and the selected channel, repository and ecosystem integrations.
- **Resource-conscious.** Targets cheap hardware (Pi 5, Mac mini). RAM and CPU budgets are real constraints, not afterthoughts.

## Position in the ecosystem

**Consumes:** clauDNA (installed as marketplace plugin on each bot, providing skills/hooks/agents); Claudron (queried for context before tasks, written to with findings after); optionally Claudosseum (receives telemetry signal from bots).

**Produces:** real-world telemetry that Claudosseum uses to score skills; knowledge content written into Claudron vaults; the actual work — PRs, code reviews, deployments, customer responses, whatever the operator's domain demands.

**Sibling boundaries:**
- Claudlobby does not define engineering-workflow skills — clauDNA does; Claudlobby's `library/skills/` are fleet-operations commands, coupled to the runtime.
- Claudlobby does not store the long-lived knowledge corpus. Claudron does.
- Claudlobby does not evaluate skill quality. Claudosseum does.
- Claudlobby is not a hosted service. It's a framework users run on their own hardware.

## In bounds for autonomous work

**Standing permissions:**
- Bug fixes in lifecycle scripts, keepalive, dispatch, fleet-state tooling
- Documentation and examples (bot archetypes, integration guides, setup walkthroughs)
- New utility scripts in `claudlobby/_runtime_scripts/`
- Test additions and coverage improvements
- Bot persona templates and example configurations
- Improvements to bootstrap tooling that don't change its public interface
- Telegram formatting helpers and channel reliability improvements

**Current sprint focus:**

> **Freshness is mechanically checkable, and each item must carry its tracking
> issue for that to work.** `claudlobby checkin selection focus-refs
> PROJECT_MISSION.md` lists the refs in this section, and the selection record's
> verify step flags any that are CLOSED. This matters because the autonomous
> sprint sources its goal from here: a picker scoring *mission alignment* against
> completed work is confidently wrong, and **no selection metric can detect it** —
> the error is in the yardstick, so alignment is measured against the same stale
> document that caused it (#974 W6). An item with no ref cannot be checked; add
> one when you add an item.
>
> **Recently shipped, removed from the list below:** per-bot GitHub App auth
> replacing the shared PAT, including the env-var pattern in bot config
> (#1271, #1272, #1273, #1274 — all closed 2026-08). They were still listed here
> as current focus after landing, which is the staleness this note exists to
> prevent.
>
> **Also removed (2026-08-28 documentation audit) — both untracked, and both
> exactly the blind spot the paragraph above warns about, since neither carried
> a ref for the mechanical check to flag:** "Integrate clauDNA marketplace
> plugin install into the bootstrap workflow" (`claudna@Claudfather` has been a
> default fleet plugin, auto-installed on bot start via the generic
> marketplace-register/install/update lifecycle in `claudlobby/_runtime_scripts/start-bot.sh`, since
> #162, 2026-05-11) and "Extend `bot.conf` with ecosystem-aware fields (clauDNA
> version pin, Claudron vault path, Claudosseum tenant ID)" (`CLAUDNA_VERSION` /
> `CLAUDRON_VAULT_PATH` / `CLAUDOSSEUM_TENANT_ID` have been composer-emitted
> `bot.conf` fields, parsed from `fleet.yaml`, since #273, 2026-05-17). Both
> predate this document's most recent prior edit (2026-08-21) by over three
> months.

1. ~~Add Claudron MCP server config to bot bootstrap~~ and document the query-before / write-after pattern — **superseded by decision C** (2026-07-18, `documentation/decisions/2026-07-18-claudron-consumption-door.md`; boundary spec §10.5.6). There is no Claudron MCP server to add to the bootstrap — it is parked as a demand-gated option. Fleet consumption goes through the **CLI door** (clauDNA's `/claudron` · `/recall` · `/capture` skills wrapping the `claudron` CLI), wired per bot by the L2 session loop: set `claudron_vault_path`, and the compositor emits `CLAUDRON_VAULT_PATH` plus the session-loop hooks. The query-before / write-after pattern is documented in a vault-wired bot's door-stamped §Shared Documentation.
2. Optional telemetry emitter: bots write structured signal to Claudosseum if configured — `CLAUDOSSEUM_TENANT_ID` is composed into `bot.conf` (see note above), but no `claudlobby/_runtime_scripts/` script or compositor module reads it to actually emit telemetry — **deferred (#2145):** #2145 keeps telemetry local; a Claudosseum consumer would read the local files.
3. Runtime-neutral observability — the agent runtimes' own telemetry normalized into the local plane, clauDNA-owned session summaries, and the runtime vocabulary Codex needs as a second composed CLI (#2145).

## Requires approval

- Architectural changes to the manager-worker pattern or dispatch mechanism
- New required dependencies (anything that adds to the prereq install list)
- Breaking changes to `bot.conf` format
- Changes that introduce a hosted dependency for the framework itself
- Cross-host fleet coordination work (explicitly out of scope for v1)
- Changes to how bot identities are provisioned (Telegram, GitHub App, MCP server config)
- New MCP servers added to the default bot template
- A new agent CLI runtime — Claude Code and Codex are admitted by name (#2145 F18); a further CLI enters by its own ratified fork

## Success metrics

- Fleets in production (humans actually running Claudlobby on their own hardware)
- Owners returning to the same project and finding successive results with review evidence at the project's declared rigor
- Bot uptime and mean time between restarts trending up
- Time from fleet scaffold to a running, paired bot trending down
- Resource efficiency holding on the Pi 5 baseline as features are added
- Number of distinct bot personas in active fleets (system supports diversity, not just one-bot deployments)
- Reduction in tribal-knowledge issues filed (docs and bootstrap maturity)

## What we choose not to build

- **A hosted version.** Claudlobby is software users run themselves. We are not becoming "Claude Code Bots as a Service."
- **General browser fleet administration.** Operational control remains with the host. The canonical Plane gives approved owners a view of their team's work and decisions, with actions limited to the scopes the host grants. The browser setup path guides approved installation, first-team launch and eligible maintenance. The account website provides entry and publishes the canonical interface. Native access and host-owned approval remain distinct from website sign-in.
- **Cross-host fleet coordination.** A Claudlobby fleet runs on one host. Multi-host coordination is interesting and explicitly out of scope for v1 — the architecture would change too much.
- **Skill or knowledge management.** That's clauDNA and Claudron. Claudlobby orchestrates bots that consume those; it does not become them.
- **Per-bot LLM provider abstraction.** Claudlobby composes and supervises agent CLIs — Claude Code today, OpenAI Codex through its execution adapter (#2145 F18/F11, #2149) — and the model stays each CLI's concern. It does not abstract LLM providers beneath the CLI, and a bot that is not an agent CLI belongs in a different framework.
