### Added — the manager's brief says how each bot of the team stands (#1361, #2206)

A manager started the day with a list of tasks and no word on who was working on them. The full brief now has a section BOTS, right after the mission, with those that need a person first:

```text
BOTS (4): 1 down, 1 waiting, 1 idle with open work, 1 working
  ben   down, last seen 3h10m ago in the middle of a turn; 2 open: Review the login page; context 182k
  cleo  waiting 40m, its task is blocked; 1 open: Write the help page; context 95k
  dora  idle 5h02m with open work; 1 open: Fix the export; context 310k
  ada   working 12m; 1 open: Plan the release; context 240k
```

- **The order:** a bot that needs a person (down, signed out, at one of Claude's first-use screens, or with a turn or a stop that needs a look), then unknown, waiting, idle with open work, idle with nothing open, working, and at the end those that were stopped on purpose or restart for an update. The manager comes last in its group.
- **The same facts as `fleet status`,** through the same function: for the same moment both say the same.
- **A bot that is to stop** says so in its line, for example `stopping after this step` or `being stopped now`, and keeps its place. A stop that nothing on the computer is finishing, or a stop on record that can't be read, puts the bot among those that need a person: neither can be counted on to end by itself.
- **What could not be read** is `unknown` with the reason, never an empty place, and DEGRADED names the source. If the whole look fails, the section says so and the rest of the brief stands.
- **Who gets it:** the manager of a team, in the full brief. A worker's brief and `brief --boot` stay as they are, and a manager without other bots gets no such section.
- **What it costs:** the brief now takes the looks that `fleet status` takes, and they grow with the team: for each bot its session, its service, its heartbeats and the end of its newest transcript. The open tasks are read once for both.

The text has a line for each of the first 10 bots and says how many it left out. The first line always counts all of them.

**For a script that reads `--json`:** `data.brief.bots` has `observed_at` and `items`, always the whole team. Don't mix it up with `data.brief.bot`, the name of the bot the brief is for. Each row has `bot`, `group`, `state`, `pane_state`, `turn`, `since`, `seconds`, `open`, `task` (`task_id` and `title` of the current one), `context_tokens`, `stopping` and the eight `stopping_…` fields as `fleet status --json` has them, and `unreadable`, which gives the reason for each field that could not be read. `stopping_begun` is new in `fleet status --json` and `bot status --json` too: true once the stop has begun, false while it waits, null without a stop. `bots` is empty when the look failed, and missing where there is no section. The schema stays 3.

### Fixed — a bot whose session did not answer read as `down` (#1361, #2206)

On a busy computer the look at a bot's session can get no answer, though the session is there. `fleet status` and `bot status` then said `down`. They now say `unknown`, with the health sign `?` and the line "its session did not answer, so whether it runs is not known". The summary counts such a bot as undetermined. A bot whose session is really gone still reads `down`.

**For a script that reads `--json`:** `state` is `unknown` for such a bot, where it was `down`, and the new field `session_undetermined` is true. `tmux_alive` stays false, as before. Nothing in Claudlobby starts or stops a bot on any of these: only `fleet status`, `bot status` and the brief read them.
