### Fixed — after an edited setting, the hints name a command that works as it is written (#3398)

- After an edit in `fleet.yaml` or a computer's `system.yaml`, the hints, the guides and the switch tables named `host update apply FULL_COMMIT_SHA`. Whoever only changed a setting has no commit to put there. They name `claudlobby host update apply` now, which takes in the edited settings.
- Without a commit the update also takes the newest version of Claudlobby that passed every test. The `fleet.yaml` reference and the page on updates say so.
- Lines that mean one certain version, such as a reviewed change to Claudlobby itself or a canary's candidate, keep the commit.
- The first line of a bot's `bot.conf` named two commands that no longer exist. It names this one now.
- A switch row of `host doctor --json` no longer has the field `compose_steps`.
