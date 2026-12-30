### Fixed — watchdogs follow the published team while edits are pending (#3447)

An unpublished change to a fleet can no longer redirect its managed watchdogs,
browser reports or implicit alerts. The daily update reminder skips retired
senders even when the first channel refuses. Missing or conflicting membership
stops the sweep and leaves the failure visible.
