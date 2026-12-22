### Changed — Cold-start simulation (#3070)

The cold-start harness now uses Python for the history-free export, host snapshot, cleanup checks and transcript lookup. Choose a new absolute export path. Run `reap` before reusing the state directory, even if the export was removed. Earlier snapshots stay outside the export. Cleanup checks the directory identity and refreshes the process list after stopping services and sockets. The shell keeps its native supervisor calls.
