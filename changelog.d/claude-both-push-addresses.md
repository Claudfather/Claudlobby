### Fixed — a bot's push reaches every place of its remote (#3402)

- When a `github` line names the App, a key or several logins, and a remote has one place at GitHub and one elsewhere, `git` pushes to both. When the git settings have a `pushInsteadOf` or an `includeIf`, `git` can still leave one out: then give the remote a `pushurl` line for each place.
