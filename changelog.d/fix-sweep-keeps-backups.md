### Fixed — the weekly data sweep keeps a bot's backup copies

`data-sweep.sh --purge` deleted every file ending in `.bak` under a bot's `data/`, at any depth, once it was older than
30 days. Such a file can be the only copy of something. It deletes no backup now. Only the relay hook's empty markers,
`.plane-rc-relay-*`, still expire, and only where the hook writes them, directly in `data/`.

Old backups are counted in the sweep's log, one line for each bot that has some: how many, and their size together.
Nothing clears them any more: whoever relied on the sweep for that now deletes them by hand.
