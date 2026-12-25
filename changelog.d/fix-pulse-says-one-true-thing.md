### Fixed — the pulse gives a bot one cause, and the right one (#2704, #2081, #3502)

`fleet-pulse.sh` could write `pane_stuck` or `activity_stuck`, which point to a restart, beside a row that rules a restart out, or for a bot that only waited at its prompt.

- A bot with no session whose unit is gone, down or failing its starts is no longer judged for `activity_stuck`. The row that names the outage stands alone.
- `pane_stuck` is no longer written for a bot whose input box holds text, that a usage limit stopped, or that draws `pane_unknown` in the same sweep.
- A bot at an empty prompt draws no `pane_stuck`, even when keepalive left no idle marker. `elapsed_seconds` now runs from the last sign of life (a tool call, the end of a turn, a tick with no turn running, the session's start), which the row gives in the new field `quiet_since_epoch`.
