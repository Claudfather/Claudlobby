### Fixed — on macOS the hourly host health check and the vault sync ran once a day

`host-health-check` is meant to run every hour and the opt-in `vault-sync` every 15 minutes. Both said so with a `schedule` that repeats within a day. launchd takes only one time of day from a `schedule`, so on macOS the check ran once a day at midnight and the sync once a day at 06:00. Both now use `interval`, and run as often on macOS as on Linux (#810).

On Linux they run as often as before, with these changes:

- **Another minute.** Each job has its own fixed minute and second on the host, as every other `interval` job. The health check no longer waits a random time of up to five minutes. The vault sync keeps its random delay of up to two minutes, so that two hosts don't meet at the remote.
- **No run to make up for.** After the host was off, a job runs at its next point, and no longer at once.

A host whose own `system.yaml` sets a `schedule` for one of the two keeps that schedule. If it relied on the packaged `persistent` or, for the health check, `randomized_delay`, set that there too.
