### Fixed — A project merge depends only on the commits themselves

- Claudlobby reads a project's shared repository, and the bots' copies of it, without following settings or
  replacements found in it. `claudlobby project merge`, setup and the workspace's project cards all read it this way.
  What the repository does for a bot's own push is unchanged: `main` still moves only through an approved merge.
- A shared repository that was cloned without some of its files (`git clone --filter`) no longer fetches them. A
  merge that needs one of them refuses, and `main` stays as it is.
