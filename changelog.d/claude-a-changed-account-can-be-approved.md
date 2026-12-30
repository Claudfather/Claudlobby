### Fixed — An update names the file of yours that changed, and there is always one way on

Where `claudlobby update` or `claudlobby host update apply` refuses because `~/.gitconfig`, a team's own file or the settings
of a Claude account changed since the last update, it now says which one. `claudlobby config apply` shows the change and asks
once.

- **The settings of a Claude account** are named one by one, with how many permission entries came or went, and never what they
  say. Only you can say yes to such a change, in your own terminal. Before, it could only be declined.
- **No change any more:** a file that only the later version reads, and the plugins that a team's first start installs.
- **A computer whose last update kept no such list** is asked once, by `claudlobby host update apply` in your own terminal,
  whether to take its files as they are.
