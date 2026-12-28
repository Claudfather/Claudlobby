### Added — link a GitHub App that exists to a team (#3403)

`claudlobby --fleet TEAM connector link github --existing` asks for the App's ID and its key file, and GitHub says the rest. It shows the App's name, the repositories that it reaches, those of the team's projects that it doesn't, and each permission that it lacks. One `yes` saves the App's three values in the team's `.env` and a copy of the key, and the command then says what to change in `fleet.yaml`, for the file as it is: a list of connectors that is there keeps what it has. Run again, it keeps what is saved with Enter, goes on with a link that broke off, or takes a new key. No bot uses the App before `fleet.yaml` says so.

### Changed — a bot whose `github` line names its login takes no value of another App (#3403)

When such a bot signs in as the team's App and lacks one of its three values, `gh` and `git` stop and name it. Before, the value came from the App that `host github-app setup` had saved for this computer. Bots with the older settings still get it from there.
