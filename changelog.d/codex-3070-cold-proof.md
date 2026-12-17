### Changed — Cold-start simulation (#3070)

The cold-start harness now uses Python for the history-free export, host snapshot, cleanup preview and transcript lookup. Choose a new absolute export path. Preparation refuses to clear an existing directory or replace an active run. Earlier snapshots stay outside the export when a later run starts. The shell keeps its native supervisor calls.
