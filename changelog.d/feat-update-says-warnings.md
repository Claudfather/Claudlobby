### Added — an update and a first setup say what the check of the configuration warned about (#2153)

The check runs in every update and in a first setup, but its warnings went nowhere: a team without its Telegram token was
"prepared", and its bot then started without a connection. Now `fleet setup`, `host update apply` and `continue` list the
warnings on the terminal, while every bot still runs. A line has the category, the team, the bots and, for a credential or a
flag, the name of its variable. An update gives a line only to what is new since the one before, and counts the rest.

- **It never shows a value** or a warning's own text. `claudlobby --fleet TEAM config validate` shows the texts, as before.
- **No warning stops an update.** `host update status` says how many there were, and `--full` and `--json` have the list.
- **The update that installs this says nothing yet,** because the version before it runs it. The next one lists every warning.
