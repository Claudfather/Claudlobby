### Fixed — An update names the file of yours that changed, and the way on

Where `claudlobby update` or `claudlobby host update apply` refuses because `~/.gitconfig`, a team's own file or the settings
of a Claude account changed since the last update, it now says which one. `claudlobby config apply` shows the change and asks
once.

- **The settings of a Claude account** are named one by one, with how many permission entries came or went, and never what they
  say. `config apply` takes such a change only with your yes, typed in your own terminal. Before, it could only be declined.
- **A bot's Telegram access file:** `config apply` takes a change there after your yes. Before, it could only be declined.
- **No change any more:** a file that only the later version reads, and the plugins that a team's first start installs.
- **A computer whose last update kept no such list** can't tell which file changed, or whether one did. There
  `claudlobby host update apply` asks once, in your own terminal, whether to take its files as they are.
