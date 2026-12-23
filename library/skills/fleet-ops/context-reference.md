# Context-management reference

The `context-management` protocol sends you here for a percentage: `N% until auto-compact`, `NN% context used`, or someone who asks you for one. These are three of its sections in full, each with the measurements and reasons behind it.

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

On the figure's two forms: they come from a read of Claude Code 2.1.322's code,
not from a pane.

- The footer shows `N% until auto-compact` whenever Claude Code holds the
  conversation to an autocompact window, and `NN% context used` only when it
  holds it to none. It holds any window set in settings or in the environment.
  With none set, it holds a model with a native 1M window to its own 1M window
  by default. `auto_compact_window: auto` composes a per-model `"auto"`, which
  Claude Code reads as none set, so the footer is the same under it.
- In `N% until auto-compact`, N is the share left of the room up to the point
  where Claude Code compacts: the window less the autocompact buffer that
  `claude -p "/context"` shows (33k tokens on 2.1.322). In `NN% context used`,
  N is the share used, out of the window less the up-to-20,000 tokens Claude
  Code keeps for its output.
- With autocompact off, the footer reads `Context low (N% remaining)` instead.
- Where either form starts to render has not been measured.

Measured across all 21 bots on this host in August 2026 (#1303), when the
figure read `NN% context used`: one rendered `98% context used` while twenty
rendered nothing, and the panes were structurally identical — a fixed slot whose
*content* is conditional, not an element that appears.

On "a live gauge, not a one-time alarm":

It moved with use: in August 2026 the same bot read `97%` and then `98%`
minutes later.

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

On "Lean on subagents early":

This rung used to be keyed to "above 50%"; the action never
needed the number, and doing it early is close to free.

## Your duty when you notice one

**Say so in your next linked progress report, in plain words, including the literal token
`context-degraded`.** That token is what your manager routes on — it is
searchable in the recorded report in a way a prose hedge is not.

```bash
claudlobby --json assignment progress ASSIGNMENT_ID --summary "context-degraded — re-read auth.py twice this session; 3 units done. Safe for a fresh session, no WIP." --request-id PROGRESS_UUID
```

Then state whether a fresh session is safe **right now**: is your work committed,
is a report pending, is a PR half-open? The manager relieves
your context with a compaction (`bot compact`) or a fresh session (`bot restart
BOT --fresh`, which resumes from your saved handoff); a plain restart continues
this same conversation and relieves nothing.

Then take no further major task until the manager answers. Raising it early is
the cheap path — a fresh session costs minutes, a degraded review cycle costs more —
and pushing through silently is the failure mode this protocol exists to
prevent.

On "state whether a fresh session is safe **right now**":

That is the part only you know, and it is
what decides whether the manager acts immediately or waits.
