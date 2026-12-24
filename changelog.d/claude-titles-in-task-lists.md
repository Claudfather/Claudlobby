### Fixed — task titles read as plain text in `task list` and `task show`

`claudlobby task list` and `claudlobby task show` print a task's title on one line, with control characters written out, as
`claudlobby fleet inbox` does already. `--json` does not change.
