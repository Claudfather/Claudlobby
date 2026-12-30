### Added — `host doctor` names a `.env` that is not for its owner only

A new `env-modes` rung looks at the mode of each `.env` the fleet's bots read as they start, at the host, root, fleet and bot levels, and warns for each one that group or others can use. It reads modes only. The getting-started, first-team, integrations and web-app example pages, `.env.example` and `.env.seed.example` now say to `chmod 600` a `.env` you make by hand, and the first-team page links the GitHub token's steps and scopes.
