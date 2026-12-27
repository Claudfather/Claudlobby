### Added — `config validate` says when a bot's sandbox lists are not applied (#1667)

With `sandbox.enabled` off or not set, the default, a bot's `network_allowed_domains` and `filesystem_allow_write` lists are written to its settings, and Claude Code applies neither while the sandbox is off. `config validate` now prints one `note:` line for the team that names those bots, and `--json` carries it in `notes`. A note is no warning: it changes no exit status, also not with `--strict` or `--warn-baseline`. The seed, `fleet.yaml.example` and the schema page say the same. Nothing composed changes.
