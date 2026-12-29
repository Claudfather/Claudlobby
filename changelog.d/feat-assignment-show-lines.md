### Changed — `assignment show` says the task, who holds it or how it ended, and the last report

Without `--json`, `claudlobby assignment show` now prints, under its first line: the task's title; who holds the assignment, since when and until when, or who held it and how it ended, with who holds the task now where it went on; and the last report recorded on the assignment. The `delivery`, `instructions_state` and `waiting` lines follow them. The output of `--json` is unchanged.
