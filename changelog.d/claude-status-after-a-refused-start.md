### Changed — `host update` says when a first team is prepared, not started

When preparing the first team of a new installation is refused or cut short, the next `host update continue` finishes preparing it and starts nothing. It says that the team is prepared, not started, and `host update status` says so too, with the next command. A second `continue` starts the team. After a `fleet setup --plan-only` that succeeded, one `continue` starts it, as before.

### Fixed — `host update status` still shows the last update after a team's start was refused

When a team's start was refused, `host update status` showed no update at all, although an earlier one had finished. It shows that one again. `fleet add` also prints the new team's mission in its plan.
