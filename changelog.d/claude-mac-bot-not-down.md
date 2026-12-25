### Fixed — on a Mac, `fleet status` and `bot status` call a running bot up

On a Mac the program that starts a bot may end while the bot goes on working in its own session. `fleet status`, `bot status` and their `--json` answers called such a bot down, while `host doctor`, `bot list` and `fleet reconcile` called it running. Status and doctor now follow one rule, `service_running` in `claudlobby/status.py`: on macOS an enrolled, loaded service that reads `inactive` counts as running while the bot's session is live.

- `--json` then has `service_active: true` and keeps launchd's own word in `service_sub: "inactive"`. `bot status` says that the launcher has ended and the session goes on.
- A bot whose session is gone, or whose service has failed, still reads as down. Linux is unchanged.
- A service that launchd does not have loaded is now named `unloaded`. It reads as down in status, as before, and `host doctor` now reports it too.
