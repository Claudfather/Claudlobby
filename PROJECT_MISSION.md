# Project Mission — Claudlobby

## North star

Give a small organization a specialist team that can own a recurring business responsibility on hardware it controls. The team keeps work moving through interruptions, brings people the decisions that need them, and shows in plain language what changed, how it was checked, and whether it helped.

Make that team easy to run on cheap hardware, such as a Pi 5 or Mac mini. The team knows the goal it serves, chooses work that advances it, and closes that work at each project's declared rigor.

## What Claudlobby is

Claudlobby composes and supervises a fleet of agent-CLI bots on one Linux or macOS host. Each bot has its own identity, configuration and state. A manager coordinates workers, and the host keeps the record of tasks, assignments, reports and receipts. [Architecture overview](documentation/architecture/overview.md)

The host owns the fleet's configuration, records, permissions and actions. An optional website can provide screens and an account. It acts only through grants the host approves, and a standalone installation works without it. [Website boundary](documentation/architecture/website-boundary.md)

Claudlobby supervises agent CLIs, and each CLI owns its model selection. Admitting an agent CLI is a ratified decision, and each new CLI needs its own. [Agent CLI decision](documentation/decisions/2026-10-05-f18-agent-cli-runtimes.md)

## Guiding principles

- **Keep authority and records on the host.** Use the operator's approved scope and grants. Preserve the original record through interruptions, including outcomes with an uncertain receipt.
- **Give each bot a distinct identity.** Keep its role and state identifiable. Use scoped credentials and separate service identities where an integration supports them. Where it cannot, label each action with the bot's name and role.
- **Use the manager-worker pattern by default.** Managers coordinate assignments and review. Workers carry out their assigned work. Use the operational record to distinguish dispatch, delivery, completion and review.
- **Make setup and recovery first-class operations.** Give the operator a review step before first publication, and preserve in-flight work through managed changes and restarts.
- **Keep operating costs practical.** Treat RAM, CPU and the operator's time as constraints.
- **Keep status plain and checks rigorous.** State what changed, how it was checked, and what still needs a decision or evidence.

## Position in the ecosystem

Claudlobby owns composition, grants, supervision and fleet operations. clauDNA owns engineering workflows and portable skills. Claudron owns durable knowledge, which bots reach through its CLI. Claudosseum owns skill evaluation. Runtime telemetry stays on the host unless an explicit integration reads it. [Claudron consumption decision](documentation/decisions/2026-07-18-claudron-consumption-door.md)

## In bounds for autonomous work

- Bug fixes in supervision, recovery, dispatch and fleet-state tooling
- Documentation and examples, such as bot archetypes, integration guides and setup walkthroughs
- Test additions and coverage improvements
- Operator tooling that does not change a public interface
- Bot persona templates and example configurations
- Reliability and formatting of the messaging channels the fleet already uses

## Requires approval

- Architectural changes to the manager-worker pattern or the dispatch mechanism
- New required dependencies
- Breaking changes to the bot configuration format
- A hosted dependency for the framework itself
- Coordinating a fleet across hosts
- Changes to how bot identities are provisioned, such as messaging, GitHub or MCP server configuration
- New MCP servers in the default bot template
- A new agent CLI

## What success looks like

These outcomes describe the product's direction. They grant no authority: work enters through the normal intake and approval process.

1. **A reviewed result the owner can return to.** An approved goal is followed through delivery, a recorded assignment and independent review of the exact result, and the owner can find that result again after reconnecting.
2. **Work survives interruption.** After a reboot or a managed update, in-flight work keeps its task, assignment, progress and pending decisions, and the team carries on with the same work. An uncertain external outcome stays visible and is checked before any retry.
3. **The owner sees what needs a decision and what happened.** Decisions awaiting the owner, their evidence, the team's results and their review status are easy to find. A settings change shows which bots it affects before it is applied.
4. **A recurring responsibility runs reliably.** For a real responsibility the owner chooses, with its scope, cadence and acceptance bar, the record shows accepted, missed and unknown cycles, interruptions and recovery, and operator time compared with doing the work by hand.

## Operational measures

Track fleets in real use, uptime and time between restarts, time from setup to a working team, resource use on the Pi 5 baseline, and issues that come from undocumented procedures. Track whether the team reliably delivers its business result, what it costs the operator, and whether owners can return to an objective and find successive results with review evidence at the project's declared rigor.

## Product boundaries

A fleet runs on one host under the operator's control. The core supervises agent CLIs and their host-owned operations. Coordinating fleets across hosts, running fleets as a hosted service, and a provider abstraction beneath the agent CLI are outside this scope.
