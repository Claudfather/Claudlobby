### Changed — tests for what the update record refuses

Seven tests check four refusals that no other test covered: a mission edit or a dependency
lock that changes during its update, finalizing an update in the same save that leaves
preparation or after its mission edit was refused, and a new update over one that left a
bot unhealthy.
