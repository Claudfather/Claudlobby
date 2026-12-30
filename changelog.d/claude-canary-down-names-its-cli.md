### Fixed — `canary down` run from the canary's own CLI stops nothing and says which CLI removes it

A canary has a CLI of its own, and `canary down` run from there stopped the canary's bots and its recorder and refused only then, because that CLI was itself still using the installation it had to remove. It now refuses before it stops anything, and prints the command that works. `claudlobby canary up` prints that same command after "Remove with", with the full path of the CLI that started the canary, and gives it as `remove` in its JSON.

### Fixed — `host update status --progress` names the bots after a run that was killed

When an update had left a bot or a job down and the last `host update continue` was killed, the progress line only gave the number of errors. It now opens with the names and the reasons, as `host update status` does.
