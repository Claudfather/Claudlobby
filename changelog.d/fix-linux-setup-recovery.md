### Fixed — Linux setup hardening: the relay install recovers from one more stop, and starts the configuration it checked

- System tools writes each relay unit file under a temporary name and then links it to its own name. If it stopped between the two, the unit file kept a second name, and every later System tools and Serve step refused `relay_custom`. The next proposal now reads that as `partial`; once approved, the run removes the temporary name, keeps the file and goes on. A second name that no stopped run explains is still `relay_custom`.
- System tools now enables the socket without starting it, reloads, checks the units as the manager loaded them, and only then starts it. So the configuration it checked is the one that starts. If anything fails between enabling and starting, it disables the socket again.
- The readiness probe no longer reports `uncertain` for an earlier Serve request that the leaf has reconciled. The leaf already admits new requests beside it.

### Fixed — Linux setup picks up again after more kinds of interruption

- Restarting the computer clears an earlier Serve request that never got an answer, so System tools and Serve can go on.
- After a System tools run that had begun is stopped by hand (`systemctl stop`), the next one can start without a restart, unless packages or the team account were left half made.
- The team account can take the number of an account that was removed, when all that is left of it is an ended session systemd still lists as failed.

### Added — a running System tools step says when it last did something

- Its status can carry `last_activity_at`, a time read from the dates of the files apt writes. Package output is still discarded.

The leaf's pinned hash changes and the change is required. A Linux computer that is already set up is asked to approve System tools once more when the website moves to this version. A Mac is asked nothing.
