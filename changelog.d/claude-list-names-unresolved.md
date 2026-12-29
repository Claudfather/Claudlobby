### Fixed — a task list with tasks also says when the record has issues

`claudlobby task list` left out a task whose state can't be told, and said so only when it had no other task to show. A list that shows tasks now ends with the same words, for example "The record also has 1 issue (--json)." The number is the whole team's, on every page and with every filter, and also with `--merged`. The JSON and the exit status are as before.
