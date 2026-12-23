### Fixed — the weekly purge frees space when the disk is full

`data-sweep.sh --purge` first wrote the names of the old files into a temporary file and then deleted from that list. On a full disk the list was cut short or empty, so little or nothing was deleted. A log line that could not be written ended the run before it deleted anything.

The names now stay in memory. A log that cannot be written no longer ends the run: the purge goes on, and at the end the job fails with `could not write <log>` in its `script_error` event. Which files the purge may delete is unchanged. One limit is left: when there is no room even for the small scratch folder that `lib-common.sh` makes first, the run does not start, and says so.

The header of `disk-monitor.sh` now says that a failed run of this host job is recorded and pages nobody yet (#1611).
