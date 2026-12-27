### Fixed — a bot at rest behind a suggestion is idle to keepalive

Claude Code can draw a suggestion, faint, in an empty input box. keepalive read such a box as `UNKNOWN`, so a bot that
only rested there raised `pane_unknown` after 30 minutes. It is `IDLE` now, once the bot's last turn has ended:
`data/.turn-ended` can be read, no turn is open, no restart has cut off a turn since, and Claude has not refused the
sign-in. In every other case the box stays `UNKNOWN`, and `pane_unknown` names the bot as before: a turn that hangs
behind such a box is one of them. So do the lines there that ask for something: queued messages, and a message to send
again.

keepalive types nothing at a suggestion. A waiting reload and the recovery prompt wait for a bare prompt, as before.
