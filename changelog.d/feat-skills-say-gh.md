### Changed — the shared skills ask GitHub with `gh`

`prs`, `selfcheck`, `status-personal`, `sweep`, `sweep-personal` and `adversarial-review` name `gh` commands where they named the GitHub server's tools. So they also work for a bot that uses the computer's own GitHub login and has no GitHub server. Without a `gh` login, the server's tools do the same where the team has them. The two self-checks tell a working login from a missing one by `gh`'s exit code.
