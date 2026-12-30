# Project Mission — Claudlobby

## North star

Give a small organization a specialist team that can own a recurring business responsibility on hardware it controls. The team keeps work moving through interruptions, brings people the decisions that need them, and shows in plain language what changed, how it was checked, and whether it helped.

Make that team easy to run on cheap hardware, such as a Pi 5 or Mac mini. The team knows the goal it serves, chooses work that advances it, and closes that work at each project's declared rigor.

The fleet owner ratified the extension from running a fleet to pursuing a goal on 2026-07-06. The locked decision forks F1–F6 satisfy this document's approval gate for the associated dispatch and lifecycle changes. [Goal-aware fleet portfolio](documentation/plans/2026-07-06-goal-aware-fleet-portfolio.md)

On 2026-10-05 the fleet owner ratified the agent CLI scope in fork F18 (a) of the runtime-neutral observability epic (#2145). Claude Code and Codex are admitted by name. Each CLI owns its model selection, and a further CLI requires its own ratified fork. [Fork lock F18](https://github.com/Claudfather/Claudlobby/pull/2144#issuecomment-6000050806) · [Decision record](documentation/decisions/2026-10-05-f18-agent-cli-runtimes.md)

## What Claudlobby runs today

Claudlobby composes and supervises a fleet on one Linux or macOS host. Bots have distinct identities, configurations and state. The manager coordinates workers through tmux dispatch and the `claudlobby` CLI, and the host's Plane records tasks, assignments, reports and receipts. Claude Code is the supported execution runtime. The configuration validator refuses Codex execution until its adapter ships (#2149). The Plane records runtime-tagged activity locally. Broader runtime-neutral observability is tracked in #2145. [Architecture overview](documentation/architecture/overview.md)

The host owns fleet configuration, operational records, permissions and actions. Claudlobby publishes one list of what a screen can read and do, and serves no page. The optional Claudfather.ai website owns every screen, the public site and the account. Connected access requires the host's local approval. Actions require their own host grants. A standalone installation can use the CLI without a website account. Provider sign-in and integrations have their own requirements. [Website boundary](documentation/architecture/website-boundary.md)

The owner approved planning for workspace-first setup on 2026-11-21. [First-team setup record](documentation/first-team-setup.md#starting-a-computer-with-no-team)

## Guiding principles

- **Keep authority and records on the host.** Use the operator's approved scope and grants. Preserve the original record through interruptions, including outcomes with an uncertain receipt.
- **Give each bot a distinct identity.** Keep its role and state identifiable. Configure scoped credentials and separate service identities where the integration supports them. GitHub is the exception until #1606 separates bots: a fleet may share one App, so its bots share the same GitHub access, and each post carries its bot's name and role.
- **Use the manager-worker pattern by default.** Managers coordinate assignments and review. Workers carry out their assigned work. Use the operational record to distinguish dispatch, delivery, completion and review.
- **Make setup and recovery first-class operations.** Give the operator a review step before first publication and preserve in-flight work through managed changes and restarts.
- **Keep operating costs practical.** Treat RAM, CPU and the operator's time as constraints.
- **Keep status plain and checks rigorous.** State what changed, how it was checked, and what still needs a decision or evidence.

## Position in the ecosystem

Claudlobby owns composition, grants, supervision and fleet operations. clauDNA owns engineering workflows, including portable skills, and can be installed as a plugin. Claudron owns durable knowledge. Vault-wired bots use the `claudron` CLI through clauDNA workflows to recall context and capture findings. [Claudron consumption decision](documentation/decisions/2026-07-18-claudron-consumption-door.md)

Claudosseum owns skill evaluation. Runtime telemetry is recorded locally. A future evaluator could consume those records through an explicit integration. The composed tenant field is present for Claudosseum and the core has no telemetry exporter for it. Portable workflow skills and legacy lessons still present in the library are candidates for cleanup under the existing ecosystem boundaries.

## In bounds for autonomous work

**Standing permissions:**
- Bug fixes in lifecycle scripts, keepalive, dispatch, fleet-state tooling
- Documentation and examples (bot archetypes, integration guides, setup walkthroughs)
- New utility scripts in `claudlobby/_runtime_scripts/`
- Test additions and coverage improvements
- Bot persona templates and example configurations
- Improvements to bootstrap tooling that don't change its public interface
- Telegram formatting helpers and channel reliability improvements

### Current sprint focus

Keep each numbered item tied to an active issue. The selection freshness check reads issue references from these rows using `claudlobby checkin selection focus-refs PROJECT_MISSION.md`.

1. Correct current documentation that still directs operators to retired activation or planning commands (#2751).

## Requires approval

- Architectural changes to the manager-worker pattern or dispatch mechanism
- New required dependencies (anything that adds to the prereq install list)
- Breaking changes to `bot.conf` format
- Changes that introduce a hosted dependency for the framework itself
- Cross-host fleet coordination work (explicitly out of scope for v1)
- Changes to how bot identities are provisioned (Telegram, GitHub App, MCP server config)
- New MCP servers added to the default bot template
- A new agent CLI runtime — Claude Code and Codex are admitted by name (#2145 F18); a further CLI enters by its own ratified fork

## Proposed roadmap

These milestones grant no authority. Work enters through the existing intake and approval process.

1. **First reviewed result after reconnecting.** Make useful work part of first-team cold acceptance. Follow one approved goal through confirmed delivery, a recorded assignment and independent review of the exact artifact. Verify that the owner can reopen the result after reconnecting. [First-team acceptance #2002](https://github.com/Claudfather/Claudlobby/issues/2002)
2. **Recover the work already underway.** Interrupt an in-flight assignment with a reboot and a managed update. Verify that the original task, assignment, progress and pending decisions survive and that the team resumes the same work. Keep an uncertain external receipt visible and investigate it before any retry. [Recovery #986](https://github.com/Claudfather/Claudlobby/issues/986)
3. **Show the owner what needs a decision and what happened.** Show decisions awaiting the owner, supporting evidence, the team's result, and its review and acceptance status. After first-team cold acceptance, the proposed first team-settings edit changes an engineer's mission. Preview which bots the edit would affect and let the owner choose Recompose through the core operation. Inspect that original operation and confirm the saved value. The host-owned configuration and existing action grants govern the change. [Team settings #3188](https://github.com/Claudfather/Claudlobby/issues/3188)
4. **Run one recurring responsibility for 30 days.** Have the owner choose a real responsibility, its scope, cadence and acceptance threshold. Record accepted cycles out of all eligible cycles, missed cycles, and cycles with unknown outcomes. Record interruptions and recovery of in-flight work. Compare total operator minutes against a measured manual baseline for the same responsibility. [Goal-aware fleet foundations](documentation/plans/2026-07-06-goal-aware-fleet-portfolio.md#outcome-recorded-2026-08-28-re-audit-against-the-live-repo)

## Operational measures

Track fleets in real use, uptime and time between restarts, time from scaffold to a running paired bot, resource use on the Pi 5 baseline, distinct bot roles in active fleets, and issues attributable to undocumented procedures. The proposed trial adds measures of whether the team reliably delivers the business result and what it costs the operator.

Track whether owners can return to the same objective and find successive results with review evidence at the project's declared rigor.

## Product boundaries

A fleet runs on one host under the operator's control. The core focuses on supervised agent CLIs and their host-owned operations. Cross-host fleet coordination and running fleets as a hosted service are outside this scope. The Plane and optional website connection follow the host authority contract. A provider abstraction beneath the agent CLI is outside this scope.
