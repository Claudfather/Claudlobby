### Fixed — on a Mac, `fleet status` and `bot status` call a running bot up

On a Mac the program that starts a bot may end while the bot goes on working in its own session. `fleet status`, `bot status` and their `--json` answers called such a bot down, while `host doctor`, `bot list` and `fleet reconcile` called it running. Status and doctor now follow one rule, `service_running` in `claudlobby/status.py`: on macOS an enrolled, loaded service that reads `inactive` counts as running while the bot's session is live.

- `--json` then has `service_active: true` beside `service_sub: "inactive"`. `bot status` says that the launcher has ended and the session goes on.
- A bot whose session is gone, or whose launcher launchd is about to start again, still reads as down. Linux is unchanged.
- A service that launchd does not have loaded now reads `unloaded` where it read `inactive`. Status calls it down, as before. `host doctor` now reports it also while the bot's session is live; `bot list` and `fleet reconcile` don't look at that.
