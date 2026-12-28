### Added — update the managed software separately from fleet settings (#3447)

Run `claudlobby update` on the installed host to take the newest tested software and leave pending fleet edits on disk. Use `claudlobby config apply` to review those edits separately. On an existing managed installation a new `host update apply` now requires clean declarations and unchanged effective settings. Scripts that published settings with that command must switch to the settings review workflow.
