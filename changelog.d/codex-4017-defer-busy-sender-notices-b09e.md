### Fixed — A sender starting or compacting no longer holds up a ready worker (#4017)

When the watcher finds a sender starting or compacting, it keeps the failure notice for the next minute.
This gives other bots time to receive queued messages and assignment instructions.
