### Fixed — the alert about a full disk goes out when the disk is full (#2484)

On a disk with no free space, the one alert about it was not sent. `disk-monitor.sh` wrote its log line first, and a line that could not be written ended the run. It and `tg-post.sh`, which posts the alert to Telegram, also stopped at start-up when no temporary folder could be made.

The alert now goes out first. A log that cannot be written no longer ends the run: at the end the job fails, with `could not write <log>` in its `script_error` event. Neither script makes a temporary folder any more (each sets `LIB_COMMON_NO_SCRATCH=1` for `lib-common.sh`), and `tg-post.sh` hands curl its address through a pipe instead of a file. The lookups that find an alert's chat and sender, and the code that types its line into the manager's pane, no longer use here-documents or here-strings, which bash keeps in temporary files before version 5.1, as on macOS. So that line is sent there too.

Limits: the check still runs once a day, and other scripts still need the folder to start.
