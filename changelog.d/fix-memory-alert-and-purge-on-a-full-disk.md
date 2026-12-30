### Fixed — the memory alert goes out when its log cannot be written

`fleet-memory-check.sh` wrote its log lines before it sent the alert, and a line that could not be written, as on a full disk, ended the run. The alert now goes out first. A log that cannot be written no longer ends the run: at the end the job fails, with `could not write <log>` in its `script_error` event.

The check needs no temporary folder any more, so it also starts when there is no room for one.
