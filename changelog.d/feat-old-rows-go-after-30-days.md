### Changed — old `tool_call` and `wip_uncommitted` events go after 30 days (#1620)

These two types make up nearly all events, and they stayed for good. The nightly job that deletes old metric samples
now deletes them too, on every install, in small steps with pauses. Every other event and the ingest ledger stay.

Where they have piled up, the first night saves a checked copy of the whole record beside it and deletes none of them.
The following nights delete only while that copy is there, until the backlog is gone. The copy stays until a person
deletes it: `claudlobby plane doctor` names it. Without room for the copy nothing is deleted, and the job says why. An
install without a backlog never gets a copy.

`PLANE_PRUNE_SYSTEM_EVENTS_ENABLED` has no effect any more. `PLANE_PRUNE_ENABLED=0` still turns the whole job off, and
`--days N` still sets the window. `event list` says when its window reaches back to where these events are no longer
kept, and `task reviews` dates the record by its ledger.
