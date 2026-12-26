### Changed — the brief shows one line for each problem, not one for each sweep (#1600)

A fault that lasts is recorded again on every sweep, so one stuck task could fill the alerts of `claudlobby brief` with rows that all say the same. Now each problem has one line: what it is, which task or unit, how often, since when and when it was last seen. The problem seen last comes first, because a cut must never hide what is still going on.

```text
ALERTS: 3 problems in 17 critical events, last 24h, UTC
  overdue_dispatch      wi_example  14 times, 09-02 09:10 to 10:15
  crash_loop            ada.service  once, 09-02 09:35
  unit_missing          ada.service  2 times, 09-01 12:10 to 09-02 08:45
```

Events are one problem when their type, bot, source and details agree. Left out of that are only details that measure (how long, a moment, how often a unit was started again) and details that say how it stands just now (the unit's state, whether a turn was running, what the screen showed, whether it was resumed). An event whose details were cut when it was recorded is never put together with another.

The text shows 10 problems and `--json` 20. When there are more, both say how many and give the command that lists every event. "none" is said only when the whole window could be read. `claudlobby fleet inbox` counts the same way.

**For a script that reads `--json`:** `data.brief.alerts`, and `data.attention.alerts` of `fleet inbox`, was a list with one entry for each event and is now an object. `events` and `problems` count the whole window, `shown` has the problems (`type`, `bot`, `source`, `about`, `count`, `first`, `last`, and `data` with the details of the newest event), and `list_command` is the command for the single events. What is recorded, and `claudlobby event list`, stay as they were.
