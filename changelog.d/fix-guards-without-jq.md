### Fixed — the guards keep working on a computer without `jq`

The guards that check a bot's git, kill, credential and GitHub commands used `jq` to read each request. On a computer without `jq` they now use Python instead, and give the same answers. They still record that `jq` is missing, so that you can install it.
