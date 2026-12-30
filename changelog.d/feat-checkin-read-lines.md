### Changed — `checkin list` and `checkin show` say when, what for and why

Without `--json`, a line of `claudlobby checkin list` now has the time, the project and the tasks after the ID, who and the decision; a workstream wait says since when; and an empty answer says so and names the filters. `claudlobby checkin show` also gives the time, the project, each task and how it stands, the reason, why the check-in did or did not ask a person, and what it held back. A record that can't be read says so and keeps its ID. Each text stands on one line. The output of `--json` is unchanged.
