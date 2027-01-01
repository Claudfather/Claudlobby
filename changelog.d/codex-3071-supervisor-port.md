### Changed — Manage bot services and recover orphaned sessions through the CLI (#3071)

Fleet status, doctor, bot operations and managed updates now share a Python adapter for systemd and launchd. The updater retains a verified copy of the supervisor code so it can resume the original request across a checkout change. Job removal checks the installed definition and process identity before stopping a service.

On Linux the Python adapter stops and restores timed jobs in groups. It verifies each unit separately and resumes an interrupted group one unit at a time. A missed timer does not run its job during restore.

On macOS, `host update plan` starts each system job inspection with less overhead. It still checks the complete inventory twice within the same eight-second limit.

When a ready bot has lost its service, `fleet reconcile` now shows the repair command. Run `bot start NAME --adopt` to checkpoint that bot and return it to supervision with its session intact. On macOS, a full socket queue no longer counts as proof that the bot stopped.

The legacy bot installers have been removed. The old reconcile script’s `--enroll` option still prunes fleet state and leaves running sessions alone. Software-only updates verify the launcher from the installed revision, including after a rollback to the earlier layout.

After a rollback, `claudlobby update` verifies the recovery updater against the original request’s starting revision, even after the operator declines a settings change. Pending fleet edits can stay on disk while the operator selects the next tested release.

If a generated service file is missing, bot start and restart point to `claudlobby config apply` for a reviewed repair. They leave the service untouched.
