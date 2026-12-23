### Fixed — the event reference matches what `event list` returns (#2759)

The `fleet-pulse` skill's event schema names the fields an event row carries, and its `--critical` recipe says which actionable types that filter leaves out.

### Changed — the fleet event table is read when an event arrives

The `fleet-observability` protocol keeps what a manager needs on every turn and says when to read `fleet-events.md`, a new page beside the `fleet-pulse` skill that holds the event table and the push rules word for word.

### Changed — the GitHub cases are read when one happens

The `github` integration keeps what a bot needs on every turn and says when to read `github-cases.md`, a new page beside the `fleet-ops` skill that holds the 401, 403, 30-file, permissions, exit-status and same-identity cases word for word.
