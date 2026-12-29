### Changed — `task list` says who has a task, since when and until when

Without `--json`, a line of `claudlobby task list` was the task's ID, state and title. It now holds, tab-separated: the ID, the state, who has the task (`nobody` where no one does), since when, its deadline and the title. A deadline that has passed reads `late`, and `due —` means there is none. Times are written as `claudlobby host job status` writes them, in the computer's time zone. The title is now the sixth column, not the third. The lines of `--since` and the output of `--json` are unchanged.
