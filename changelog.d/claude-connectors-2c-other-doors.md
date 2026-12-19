### Changed — `host doctor` reads the key check and contacts no provider (#3400)

`claudlobby host doctor` no longer calls GitHub or Railway itself. Its `credentials` rung shows what the newest key check recorded for the fleet (the hourly `creds-check` job, or `host credentials check` run by hand), grouped as the job groups it, and when that run happened. `host doctor --live` runs the key check now: it first prints the addresses it will contact, then tests only the keys the fleet's bots declare, so a token that is only in your shell is never sent (#1377). It records nothing and sends no message.

**What to do:** nothing. If doctor says no key answer is recorded yet, wait for the hourly job or run `claudlobby --fleet <fleet> host doctor --live`.

### Fixed — `host doctor` reports missing and empty keys from every `.env` level (#1661, #1662)

The `env-vars` rung reads all four `.env` levels a bot starts with (computer, root, fleet and the bot's own), so a key set only in `~/.env` is no longer reported missing. Missing and empty keys are listed in the same run, each with the bots that need it; a value that is only in your shell is named as such.

### Fixed — `config validate` no longer crashes on an unknown credential source (#1817)

A `credential_sources` entry naming a source that does not exist is reported as a validation error, with the known sources and the closest one, instead of stopping validation with an internal error.

### Fixed — a key a project declares counts as declared (#2489)

`host credentials reconcile` counts `validation.preview.bypass_env` in `projects.yaml` as a declaration, made by the bots whose `scope.repos` reach the project. A stored value for it is no longer reported as unused, and a missing one is reported like any other declared key.
