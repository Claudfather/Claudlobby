### Fixed — the first team can be prepared on a new Mac account

- `host setup` offers `~/Library/LaunchAgents` as the place for the services, and a new Mac account doesn't have that
  folder until some program makes one. `fleet setup` then stopped with `first fleet preparation refused`. Preparing the
  first team now makes the folder, private to the account, as it already did on Linux.
- It does so only in the account's own home, and only when that is one of the folders that `host setup` offers. A link
  on the way, or a home or `~/Library` whose rights let others write, stops the preparation instead. A folder that is
  already there keeps its rights.
