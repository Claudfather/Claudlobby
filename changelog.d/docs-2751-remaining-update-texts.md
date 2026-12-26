### Changed — the last texts that sent a reader to retired update steps (#2751)

The owner-workspace guide, the check-in skill, the observable-plane guide and the guide for holding an old
source-puller say what runs today. The cold-start guide and its test name the commands that refuse `--fleet`
and `--seed` today: `host update apply`, `host update continue` and `config diff FINGERPRINT`.

Printed texts: `config validate` and `config explain` answer a missing library package with "Run the installed
claudlobby command." `config diff FINGERPRINT` states the restart scope as it is: an update that has something
to apply stops every running bot and starts it again, and a stopped bot stays stopped. The refusal for a
changed `plane-owner` script names the installed `claudlobby` command.
