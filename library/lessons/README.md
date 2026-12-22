# library/lessons/

> **FROZEN (L3, boundary re-architecture — 2026-07-23).** This directory is closed to new
> content. Durable knowledge — the "we learned this the hard way" corpus — now lives in the
> **Claudron vault**, reached at session time through the knowledge door, not composed from a
> parallel tree here.
>
> **Where new content goes now:**
> - **A referential finding** (an incident, an environment fact, a domain lesson) → capture it into
>   the vault with `/claudna:capture` (or `claudron capture`). It surfaces later through
>   relevance-ranked recall — see the door-stamped **§Shared Documentation** in a vault-wired bot's
>   composed `CLAUDE.md`.
> - **A bot-steering rule** (imperative "always/never do X" behavior — a pointer cannot steer
>   behavior) → a `library/protocols/` pattern or a `library/guardrails/` rule, which keep rendering
>   in-context.
>
> **Existing files are retained** as the composition fallback for **non-vault** fleets (a fleet with
> no `claudron_vault_path` still renders the lessons it lists in `fleet.yaml`). They also carry the
> provenance behind the protocols/guardrails they motivated. The referential subset
> was meant for the vault; a converter once copied it in and has since been removed, so a new
> installation does not get these notes in its vault. The per-note verdicts are recorded in
> "Where each note went" below. Removal of these files is a
> later, scheduled release — not this one.

## Where each note went

The verdict recorded for every note when this directory was frozen (2026-07-23). A new note
is not listed here: it goes to the vault or to a protocol or guardrail, as above.

**Referential, meant for the vault** (the extra recall tags beyond `lesson` and the topic folder are in parentheses):

- `dbt/dim-first-architecture.md`, `dbt/incremental-unique-key-discipline.md`, `dbt/parse-vs-execute-time.md`, `dbt/semantic-layer-discipline.md`
- `design/addition-earns-place.md`, `design/whitespace-earns-weight.md`
- `migration/dotenv-export-prefix.md` (env), `migration/preserve-existing-env.md` (env), `migration/tmux-server-env-inheritance.md` (tmux, env)
- `railway/fail-loud.md`
- `raspberry-pi/sdhci-uhs-quirk.md` (hardware)
- `review/empirical-verification.md`, `review/mutation-testing-default.md`, `review/root-cause-not-symptom.md`, `review/stacked-pr-squash-corruption.md` (git)
- `snowflake/clustering-earns-its-cost.md`, `snowflake/transient-table-recovery.md`
- `telegram/mcp-drops.md`, `telegram/orphaned-poller-single-consumer.md`, `telegram/plain-text-escape-incident.md`
- `private-repo-screenshots.md` (github, screenshots), `telegram-bot-group-setup.md` (telegram, setup)

**Behavior rules, not for the vault; they render in context from their home:**

- `messaging-channel-discipline.md` → `protocols/messaging-channel-discipline`
- `tmux-dispatch-shell-expansion.md` → `guardrails/shell-quoting-in-generated-commands` (carries the `set +H;` rule)
- `orchestration/consensus-before-escalation.md` → `protocols/consensus-loop` (already carries the loop)

"We learned this the hard way" notes. Specific incidents, retro findings, or empirically-discovered failure modes that bots should know about — distinct from rules (guardrails) or workflow patterns (protocols).

## What belongs here

- **Postmortem-style notes** — "On 2026-04-15 the Railway CLI auth failed silently because the token format changed. Now we always probe with `railway whoami` before any deploy operation."
- **Empirical workarounds** — "When the Notion MCP returns a 502, retrying immediately fails. Wait 30s before retry."
- **Subtle bugs in tools we depend on** — "Anthropic API streams sometimes split a tool-use block across two SSE messages; the SDK handles it, but custom parsers must buffer."
- **Internal incidents that motivated current rules** — "issue #NN: PATs silently expire; the hourly key check was added to surface this within the hour."

## What does NOT belong here

- **Rules to follow** — that's guardrails (`no-push-main`, `pii-protection`)
- **Workflow patterns** — that's protocols (`dispatch`, `report-back`)
- **Capability / domain knowledge** — that's expertise

## Structure: flat, or nested by topic

Most lessons live in a topic subdirectory — `dbt/`, `design/`, `migration/`, `orchestration/`, `railway/`, `raspberry-pi/`, `review/`, `snowflake/`, `telegram/` — once a topic accumulates more than one or two lessons. A handful of general, cross-cutting lessons stay flat at `library/lessons/*.md` (e.g. `messaging-channel-discipline.md`, `tmux-dispatch-shell-expansion.md`).

Reference a nested lesson in `fleet.yaml` by its path relative to `library/lessons/`, without the extension: `lessons: [review/empirical-verification, dbt/dim-first-architecture]`. Folder expansion also works — `lessons: [review/]` pulls in every lesson under `review/`.

## Frontmatter and heading convention (deliberately differs from the rest of the library)

Each lesson file has `title:` (+ optional `description:`) frontmatter like most of the library, but **the body has no leading heading at all** — no H1, no H2. This is intentional, not an oversight: the compositor already renders `### <title>` from the frontmatter when it appends the item under `## Lessons` (see Composition below), so a heading in the body would either duplicate that or, worse, read as two stacked headings with different wording. Write the frontmatter title, then go straight into prose — every lesson file in the repo follows this.

## Composition

Each `<lesson>.md` is appended under a `## Lessons` section, in the order listed in `fleet.yaml` `lessons:`. The compositor renders the heading from frontmatter (`### <title>`) followed by the body — don't repeat the title as a heading inside the body itself.

A bot only needs the lessons relevant to its role and tooling — a designer doesn't need to know about Snowflake auth quirks.

## Example

`library/lessons/messaging-channel-discipline.md`:

```markdown
---
title: Messaging channel discipline
description: Substantive replies must go via the messaging channel tool — session output never reaches the user
---

Every substantive response to the user must be sent through the messaging channel tool (Telegram reply, Slack post, etc.). Inline text in the terminal/session output never reaches the user's device.

- Any response beyond a trivial "ack" goes through the messaging tool.
```

A nested lesson follows the same shape, just filed under a topic folder — see `library/lessons/review/empirical-verification.md` (referenced in `fleet.yaml` as `review/empirical-verification`).

## Tone

Lessons should read like postmortem notes — what happened, why it surprised us, what we changed. Not commands; observations.
