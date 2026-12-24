### Fixed — what people and bots wrote reads as plain text in `task list` and `task show`

`claudlobby task list` and `claudlobby task show` print control characters written out, as `claudlobby fleet inbox` does
already: in a task's title, in the result that `task list --since` shows, and in the pull request addresses that `task show`
lists. Each stays on one line. `--json` does not change.
