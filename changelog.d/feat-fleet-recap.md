### Added — `fleet recap` says what a team did since a moment

`claudlobby fleet recap --since 7d` (7 days without `--since`) prints the tasks the team finished, each with the pull request links its reports named, then the blocked, failed and withdrawn ones, then the open ones with who holds each. It shows at most 20 of a kind, with the totals; `--json` carries the same. Only work recorded as a task is here, and a pull request link is what a report named, not what GitHub has done with it since. The command only reads.
