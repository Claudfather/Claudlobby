### Fixed — `config explain` reads what fleet.yaml gives a bot itself

With `--bot`, a key set in the bot's `env:` or `secret_files:` is reported from
there, over any `.env` file. Without `--bot`, a row names the bots fleet.yaml
sets the key for. An empty value written in fleet.yaml reads `BLANKED` over a
real one and does not fail the command. For a key set only under `defaults.env`,
the `not_found` answer says that `defaults.env` gives a bot nothing.
