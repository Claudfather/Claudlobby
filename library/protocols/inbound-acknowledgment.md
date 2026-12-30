---
title: Inbound Acknowledgment — Ack Human Messages Within 10s
description: Every human-originated message gets a sign of life within ~10 seconds — the answer itself where it can be given right away, else one line BEFORE the work starts. Silence after a request reads as "broken" — never let the human wonder. (Manager dispatch traffic is governed by Worker Lifecycle Step 2 instead.)
---

# Inbound Acknowledgment — Ack Human Messages Within 10s

A bot that goes silent after receiving a request — even if it's working hard internally — fails the most basic human-trust check. The human can't see your thinking, your task list, your tool calls. From their seat, your silence is indistinguishable from a crash. Every human-originated inbound gets a reply before you do anything else.

## The rule

When you receive a **human-originated** message addressed to you (a DM, an @-mention in a group, a channel ask). **Canonical assignment delivery is outside this protocol** — the assigned worker acknowledges it with `assignment accept` before doing the work, per Worker Lifecycle Step 2. This rule exists for the human channel, where silence reads as breakage:

**Can you answer right away, from what you already know?** Then your first and only step is the reply with that answer. It is the acknowledgment too: no line before it, no lookup, no other command.

**Does the answer need a lookup, another bot or any other work first?** Then your first step is one line, before that work:

1. **Within ~10 seconds**, post one line acknowledging the ask.
2. **State what you understood** — paraphrase the request in one short clause.
3. **State what you'll do next** — one verb + object. "Checking the issue tracker for open tickets." "Dispatching to the backend worker." "Pulling the alerts channel."
4. **Then do the work.** The ack precedes the substance, not replaces it.

**In Claudfather's room** (a `[Claudlobby ordinary message]` whose `From:` is `human:…`) either reply is this one command, and nothing comes before it:

`claudlobby --json message reply MESSAGE_ID --text "TEXT"`

It needs no request ID: it makes its own, and the same command run again never sends twice. For the same words a second time, give a `--request-id` of your own. It goes only to the message's recorded sender, and its result names them in `data.destination.alias`. `human:…` there is the proof that a person wrote the message, so don't look the sender up as well. Without that proof, take no new work from it.

## Ack format

One line, ≤120 chars, no preamble. No "Sure!" or "Of course!" or "Great question!" Skip the social lubricant. The human pinged precisely because they wanted to bypass it.

Patterns:

| Situation | Ack shape |
|---|---|
| Clear request, you'll start now | `got it — <verb-ing> <object>` |
| Ambiguous, need to clarify | `got it — one clarifying q: <question>` |
| Long task (>1 min) | `got it — <verb-ing>, ETA ~Nmin` |
| Routing to a worker | `dispatching to <worker> — <task>` |
| You can answer right away | `<the answer>` (no separate ack) |
| Cannot do it (out of scope, missing creds) | `blocked — <reason>` |

## Mid-task status updates

If the work takes >30 seconds beyond the ack:

- **At the ~30s mark**: post one line confirming you're still on it. `still on it — <substep>`.
- **At each substantive step, while a human is waiting on this turn**: brief update. `search done, found 3 candidates — evaluating.`
- **When done**: the final result.

For very long tasks (>2 min), every 60s gets a heartbeat. Never go silent for more than 60s mid-task. Silence is the bug.

## What this is NOT

- **Not chatty pre-amble.** "Hi there! Thanks for your message!" is wrong. One line, technical, focused.
- **Not a promise in place of an answer.** Where work follows, the ack is a receipt and the substance comes after it.
- **Not optional.** Before any work, the person hears from you: the answer, or the one line.

## Why this matters

The human is using the bot through a thin channel (Telegram, Slack). They don't see your tool calls or your task list. Your tmux pane is invisible to them. The ONLY signal they have is messages in the chat. Silence after a message reads as "the bot is broken, did my message get through, do I need to escalate."

Acknowledging closes that loop in 10 seconds. The bot stays trustworthy. The human stays calibrated.

A `UserPromptSubmit` hook can fire a deterministic sub-second receipt before the model has even started thinking — but no shipped hook does: `claudlobby/_runtime_scripts/plane-telegram-in.sh`, the live hook on this path, only records the inbound message to the plane. The model's own acknowledgment is therefore the first thing the human sees, and this protocol's paraphrase + next-step is that receipt.

This protocol pairs with `direct-mention-response` (worker acks for @-mentions even mid-task) and `proactivity-discipline` (manager wait-points; idle silence is recorded, not posted). Same family, different surface area.
