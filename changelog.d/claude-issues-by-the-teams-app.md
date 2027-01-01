### Changed — an issue that the team's own GitHub App filed counts as the team's work (#3403)

A team whose `github_app:` names its GitHub App with its `slug` no longer has to list that App by hand: its bots take work from the issues that the App filed. So one bot of the team can file an issue that another takes, whatever each of them signs in with, as it already could with the person's own sign-in. The accounts that a person lists in `ISSUE_INTAKE_TRUSTED_AUTHORS`, in `env:` or in an `.env` file, stay as they are, and any other App still counts only when a person lists it. The update restarts your bots once, as every version update does, and the rule holds from then on.

`PROJECT_MISSION.md` says that bots which share one GitHub App share its access, and that each post carries its bot's name and role.
