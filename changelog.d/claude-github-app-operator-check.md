### Changed — `host github-app` uses the same operator check as the other owner commands

`claudlobby host github-app setup` and `claudlobby host github-app token` are for an operator's own shell, checked the way the other owner commands check it. A bot, a Claudlobby timer and a caller the check cannot verify are refused before anything runs. `setup` still works before a computer's first launch, and a failed attempt there can be corrected and run again.

The setup runbook, the validator's hint and the two packaged scripts' comments no longer offer cron for these commands. A scheduled job has no supported way to get an App token; an App bot can do that work instead. Every documented `token` example now stops when no token comes back, so `gh` never runs under another login. On a Mac that has already launched, the runbook says to use a Terminal window at the Mac, not SSH or tmux.

A `token` that fails before the first launch now says that no diagnostics are recorded yet and points to `setup`, and a data root that does not exist is named in the refusal.
