### Fixed — the pulse's check for uncommitted work no longer takes the index lock in bots' repos (#3274)

On every sweep the pulse reads each bot's project repos for uncommitted work. It read them with a plain `git status`, which creates `.git/index.lock` on every run, even when the index is current, so a bot's own `git add`, `commit` or `checkout` in that repo at that moment failed with `Unable to create '.../.git/index.lock': File exists`. The read now runs `git --no-optional-locks status`, which takes no lock. Its output is the same, so the `wip_uncommitted` alert is unchanged.
