### Added — `task list` and `fleet reports list` take a time back from now

`--since 30m`, `24h` or `7d` now works on both lists, beside a time with its zone. The moment is counted once and goes into `next_cursor`, so each later page reads the same window; `task list --json` shows it as `data.since`. A value that names no time, such as `1w` or `0d`, is refused with one sentence that gives the forms and does not repeat what was typed.
