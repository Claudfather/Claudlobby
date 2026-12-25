### Fixed — a suggestion in the input box is no stuck pane, and a lost session no hang (#3502, #2704)

- `pane_stuck` is no longer written for a bot whose empty input box holds a suggestion, whatever its words are. A box that names queued messages, or that asks for a message again after an API error, still counts.
- A bot whose session is gone under a running unit draws `session_missing` alone. For a bot that names a service, `activity_stuck`, `input_held`, `usage_limit_held` and `pane_unknown` are judged only while there is a session.
- In the canary, the worker of `--worker-activity tool` shows a line that is no prompt. Its recent Read alone spares it, and `pane_stuck` comes once that Read is old.
