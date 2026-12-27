### Changed — `event list` says in each row what happened

A row of the plain list gave an event's type and little or nothing about it, so finding out what happened took `--json`. Each row now ends with a short account of the event's data: the reason or the error first, then other texts, lists of texts (the first entries and how many more), numbers, and the size of anything else. The home folder is shown as `~`, and text shaped like a key, or standing in a field named like one, is shown as `[redacted]`. `--json` is unchanged, and so are `bot_restarted` rows and `--host` rows.
