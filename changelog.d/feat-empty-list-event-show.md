### Changed — an empty task list says what there is none of, and `event show` prints the event's detail

Without `--json`, `claudlobby task list` with no task to show now says so in a sentence that names the fleet and the filters that were given, in place of `task.list: complete`. `claudlobby event show` adds, under its first line, when the event happened, which script recorded it, and a line for each field of its data, written and masked as `event list` writes them and not cut. The output of `--json` is unchanged.
