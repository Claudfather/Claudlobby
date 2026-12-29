### Fixed — a task list with tasks also says when the record has issues

When a task's record can't be made out, `claudlobby task list` said that the record has issues only if it had no task to show. A list that shows tasks now says it too, in the same words, for example "The record also has 1 issue (--json).", after the tasks and before a `next_cursor` line. The number is the whole team's, on every page and with every filter, and also with `--merged`. The JSON and the exit status are as before.
