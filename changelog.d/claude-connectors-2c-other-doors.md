### Changed — `host doctor` reads the key check and contacts no provider to test a key (#3400)

`claudlobby host doctor` no longer calls GitHub or Railway itself. Its `credentials` rung shows what the newest key check recorded for the fleet (the hourly `creds-check` job, or `host credentials check` run by hand), grouped as the job groups it, and when that run happened. If the fleet now declares a key that run did not check (a bot or key added since, or the hourly job turned off), the rung warns and names each such key and its bots. `host doctor --live` runs the key check now: it first prints the addresses it will contact, then tests only the keys the fleet's bots declare, so a token that is only in your shell is never sent (#1377). It records nothing and sends no message. The check of this computer's GitHub sign-in, here and in `host credentials check` run by hand, tests the sign-in saved on the computer, whatever `GH_TOKEN`, `GITHUB_TOKEN` or `GH_CONFIG_DIR` your shell sets and whichever bot's session it runs in.

**What to do:** nothing. If doctor says no key answer is recorded yet, wait for the hourly job or run `claudlobby --fleet <fleet> host doctor --live`.

### Fixed — `host doctor` reports missing and empty keys from every `.env` level (#1661, #1662)

The `env-vars` rung reads all four `.env` levels a bot starts with (computer, root, fleet and the bot's own), so a key set only in `~/.env` is no longer reported missing. Missing and empty keys are listed in the same run, each with the bots that need it, and either fails the rung, since a bot cannot use an empty key any more than a missing one (the key check reads them the same way). A value that is only in your shell is named as such. A Telegram token named by `token_env` that no level sets counts as present when the channel's own `.env` holds one, since the channel and the key check both read it there; the line names that file, never the token.

### Fixed — `config validate` no longer crashes on an unknown credential source (#1817)

A `credential_sources` entry naming a source that does not exist is reported as a validation error, with the known sources and the closest one, instead of stopping validation with an internal error.

### Fixed — a key a project declares counts as declared (#2489)

`validation.preview.bypass_env` in `projects.yaml` declares a key for the bots whose `scope.repos` reach the project or that keep its git copy. `host credentials reconcile`, doctor's `env-vars` rung and the key check all count it: a stored value is no longer reported as unused, and a missing one is reported like any other declared key. The key check has no check for it, so a stored value reads "not checked". `brief` matches bots to projects the same way now: `org: acme` with `repos: [widget]` reaches the project `acme/widget`, and no longer one written as just `widget`, which `config validate` already warns about.
