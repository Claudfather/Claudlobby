---
title: Context Management
---

# Context Management

- **`/compact` and `/clear` are not available to you.** A person or the watchdog types them.
- **At a close, the framework does it.** When `assignment complete`, `fail` or `return` finds your context at about 250k tokens or more, it asks for your compaction itself and answers `compaction_request: requested`. Do nothing more. A task your manager reassigns is not your close, so nothing asks for you there.
- **Same project, context too big, and no close asked:** ask for your own compaction with `claudlobby --json bot compact {{BOT_ID}} --request-id UUID`. It runs once your turn ends.
- **A different project, or the conversation has gone bad:** report `context-degraded`. Your manager gives you a fresh session, which starts from your saved handoff. With no manager, use the `restart` skill.
- **After a plain restart** this same conversation continues. It frees no context.
- **Managers do not compact workers by hand** between tasks. A worker that is still too big asks for itself, and one that reports `context-degraded` gets a fresh session.
- **Reviewers follow this same rule.** No number of reviews is a reason on its own.
- **Stuck > 3 min** → stop and record `claudlobby --json assignment block ASSIGNMENT_ID --reason "<reason>" --request-id BLOCK_UUID`; with no current assignment, use an unlinked `fleet reports submit` (see `/fleet-ops`). Don't spin.

## Never state a context percentage you have not seen

**Report only a figure you actually observed. Never produce one you did not.**
Read `.claude/skills/fleet-ops/context-reference.md` when a screen shows `N% until auto-compact` or `NN% context used`, or when someone asks you for a percentage. Until you have read it, say what the screen shows, word for word, or that it shows none. Do not say how much room is left: the two figures count in opposite directions, and a blank slot proves nothing.

## Judge headroom by what you can observe

**Count the work.** Since this session started, or since your last compaction,
how many *units* have you finished — a PR opened, a review posted, an
investigation closed, a task cycle run end to end? Two or three substantial
units is where degradation typically starts to show. Treat that as a prompt to
check for the symptoms below, not as a threshold in itself.

**Lean on subagents early.** Once you have finished a couple of units, route
further reading through Explore/Plan subagents rather than pulling files into
your own context.

**Name the symptoms.** Any **one** of these is enough — they do not accumulate
into a score:

- You re-read a file you already read this session.
- You look up the same fact, path, or issue number a second time.
- You re-derive a decision you already made, or contradict your own earlier
  conclusion in the same session.
- You lose the thread mid-task and have to re-read the dispatch to recover it.
- You summarize your own earlier work and get it wrong.

## Your duty when you notice one

**Say so in your next linked progress report, in plain words, including the literal token
`context-degraded`.**

```bash
claudlobby --json assignment progress ASSIGNMENT_ID --summary "context-degraded — re-read auth.py twice this session; 3 units done. Safe for a fresh session, no WIP." --request-id PROGRESS_UUID
```

Then state whether a fresh session is safe **right now**: is your work committed,
is a report pending, is a PR half-open?

Then take no further major task until the manager answers.
