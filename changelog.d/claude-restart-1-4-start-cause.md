### Added — every bot start records its cause

`start-bot.sh` now records one `bot_session_started` event, severity notice, for each session it starts. The event carries `cause` and `conversation` (`resume` or `fresh`).

Most starts are named by their caller:

- keepalive restarts record `watchdog`
- `bot start` and `bot restart` record `operator`
- the rolling restart records `rolling`
- the weekly worker restart records `weekly`
- the host update's restore records `update`

A unit runs `start-bot.sh` with its own environment, so the caller's `CLAUDLOBBY_START_CAUSE` never reaches it there. Instead, the supervisor verb that starts the unit (`svc_kick`, `svc_bot_enroll_exact`, `svc_activation_resume` or `svc_activation_start`) writes the cause and the current boot ID into a one-shot `data/.start-cause` just before its start call, and removes it if that call fails. `start-bot.sh` reads that file and removes it. A start refused before that call, such as a checkpoint or `--fresh` restart refused after its readiness fence, leaves no note.

A start that no caller names records one of three causes:

- `retry` when systemd counts a restart of the unit
- `boot` when the boot ID in `data/.spawn` is not the current one
- `unattributed` for any other start; the cause is never guessed

`host_boot_id` in `lib-common.sh` is the single reader of the boot ID: `/proc/sys/kernel/random/boot_id` on Linux, `kern.bootsessionuuid` on macOS. `data/.spawn` keeps its time and its meaning, and now also holds that ID. The fleet digest skill adds a standing measure: restarts per bot, by cause.

These starts record `unattributed` or `boot`, because nothing names their cause:

- `spin-up-bot.sh`, which `reconcile-fleet.sh --enroll` also uses
- a manual `systemctl` or `launchctl` call
- launchd's own retry of a failed start
