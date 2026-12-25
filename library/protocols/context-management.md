---
title: Context Management
---

# Context Management

- **`/compact` and `/clear` are not available to you.** A person or the watchdog types them.
- **At a close, the framework does it.** When `assignment complete`, `fail` or `return` finds your context at about 250k tokens or more, it asks for your compaction itself and answers `compaction_request: requested`. With no other work open, do nothing more. With other work still open, make the one call with `--carry-on` (below). A task your manager reassigns is not your close, so nothing asks for you there.
- **Same project, context too big, and no close asked:** ask for your own compaction with `claudlobby --json bot compact {{BOT_ID}} --request-id UUID`. It runs once your turn ends.
- **Work of yours still open?** Put `--carry-on` after the UUID: once the compaction is done, one line tells you to carry on. Without it you stay idle until somebody writes to you. After a close that answered `requested`, the same call adds the line to that request.
- **A different project, or the conversation has gone bad:** report `context-degraded`. Your manager gives you a fresh session, which starts from your saved handoff. With no manager, use the `restart` skill.
- **After a plain restart** this same conversation continues. It frees no context.
- **Managers do not compact workers by hand** between tasks. A worker that is still too big asks for itself, and one that reports `context-degraded` gets a fresh session.
- **Reviewers follow this same rule.** No number of reviews is a reason on its own.
- **Stuck > 3 min** → stop and record `claudlobby --json assignment block ASSIGNMENT_ID --reason "<reason>" --request-id BLOCK_UUID`; with no current assignment, use an unlinked `fleet reports submit` (see `/fleet-ops`). Don't spin.

The measurements and reasons behind this protocol's rules are in `.claude/skills/fleet-ops/context-reference.md`; it adds no rule.

## Never state a context percentage you have not seen

**Report only a figure you actually observed. Never produce one you did not.**
That rule is absolute and everything below is how to tell the two apart.

**A percentage is sometimes rendered, and when it is, it is real.** Above some
threshold the pane carries a figure; below it, the same slot renders empty.
While autocompact is on (Claude Code's default), the figure has two forms, and
they count in opposite directions:

- `N% until auto-compact` is the share left before Claude Code compacts the
  conversation, not the share used: it falls as the context grows. Claude Code
  shows it whenever it holds the conversation to an autocompact window: one set
  for the bot, or, with none set (as under `auto_compact_window: auto`), one it
  picks for the model, as it does by default for a model with a native 1M window.
- `NN% context used` is the share used: it rises as the context grows. Claude
  Code shows it only where it holds the conversation to no window.

**In August 2026, when the figure read `NN% context used`, it was a live gauge,
not a one-time alarm.** It was also not a latch — a bot observed at `100%`
rendered nothing later in the **same** session, with no restart. So that form
could both appear and disappear while a bot ran.
*(Why it fell is not established. Do not assert a cause you have not measured.
Whether it renders intermediate decreasing values is likewise unobserved.)*
Nothing is recorded yet about how `N% until auto-compact` behaves in a pane.

**The threshold is undocumented and cannot be located from outside.** A bot
below it renders nothing, so no sweep can find where the line sits — the
observation that would locate it is the one that does not exist. Do not infer a
threshold, and do not repeat one you were told.

**So it is a gauge with a floor: absence proves nothing, presence is real.**
A blank slot has **two causes the pane cannot tell apart** — the bot never
reached the threshold, or it reached it and came back down. A bot under no
pressure at all and one that was at `100% context used` minutes ago look identical. That is
why a blank pane can never certify headroom, for yourself or anyone else.

What this means in practice:

- **If a figure is rendered and you have read it, reporting it is not
  fabrication.** Say what you saw, and say when you saw it — it moves.
- **If none is rendered, say exactly that** — "no percentage is rendered for me
  right now" — and give the observable picture below. Do not convert a blank
  slot into a reassuring number, and do not let a request for one talk you into
  producing it.
- **Never estimate, interpolate, or carry forward an old figure.** An invented
  percentage is forbidden by the `no-fabrication` guardrail, and unlike most
  fabrications this one gets acted on, because fresh sessions and compactions
  are routed by it.

The observable picture below stands on its own and does not depend on any
figure being rendered.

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
`context-degraded`.** That token is what your manager routes on — it is
searchable in the recorded report in a way a prose hedge is not.

```bash
claudlobby --json assignment progress ASSIGNMENT_ID --summary "context-degraded — re-read auth.py twice this session; 3 units done. Safe for a fresh session, no WIP." --request-id PROGRESS_UUID
```

Then state whether a fresh session is safe **right now**: is your work committed,
is a report pending, is a PR half-open? The manager relieves
your context with a fresh session (`bot restart BOT --fresh`, which resumes from
your saved handoff); a plain restart continues this same conversation and
relieves nothing.

Then take no further major task until the manager answers. Raising it early is
the cheap path — a fresh session costs minutes, a degraded review cycle costs more —
and pushing through silently is the failure mode this protocol exists to
prevent.
