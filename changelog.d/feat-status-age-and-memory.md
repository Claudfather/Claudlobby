### Added — `fleet status` says how long each bot's session has run and how much memory it holds (#3262)

A session that has run for weeks can hold far more memory than a fresh one, and nothing showed it. The table has two new columns, UP FOR and MEMORY, and `bot status` has a line for them:

```text
  Process:    up 9d4h, 1,210 MiB of memory, 130 MiB of it swapped out
```

- It is the session's Claude process with everything below it. On Linux the memory is counted as the swap alert counts it, with what is swapped out. A Mac says nothing about swap, and the line says so.
- What could not be read shows as `?`, with the reason in `bot status` and in `--json`, never as 0. A bot without a session has `--`.
- `--json` has the same as numbers in `process`.
- It only shows them: no limit, no alert, no restart. The manager's brief is unchanged.
