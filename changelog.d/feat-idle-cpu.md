### Added — `fleet status` says how much of a core each bot takes while it is idle (#3262)

An idle bot that keeps a core busy showed only in the computer's own process list. The table has a new column, IDLE CPU, and `bot status` has a line for it:

```text
  Idle CPU:   0.4% of one core, read 1m ago
```

- keepalive reads it: the processor time that the bot's Claude process had between two idle ticks with no turn in between. No tick waits for it, and a reading that fails changes nothing else keepalive does.
- It is that process alone, without what runs below it. While a turn runs the last reading stays, with its age; a new session starts without one.
- `?` means that there is no reading of this process yet, and never 0. `--json` has the reading and its time in `process`.
- It only shows the value: no limit, no alert, no restart.
