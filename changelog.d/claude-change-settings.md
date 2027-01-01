### Added — A team and its bots can be changed from the workspace

The computer run of the workspace takes `settings`: a team, or one of its bots, and one or more of its name, its mission,
and for a bot also its voice and its model. They change together. One card shows each before and after, and every bot that
restarts, with the step it is in. After the yes every bot finishes its step, then all of the computer's bots restart. The
overview tells each team's mission and, as `settings_change`, how the last change stands. What a bot may do never changes
this way: a difference there ends the change.

### Added — The workspace's cards have the names that people gave

A card that names a team or a bot with a `display_name` has it in `names`, beside the short names.

### Changed — The workspace's list of projects offers only what a team can be given

`setup/projects` lists the repositories that a change of a team's projects takes, by the same check. A team whose
file isn't under `local/` is listed too, with `team_file_elsewhere` as the reason why it can't be changed there,
and a list that is written on one line or with an anchor reads as `team_file_edited`.

### Fixed — A project change that was taken on is no longer told as cancelled

When the run is stopped just after the computer took the change on, it ends as `change_unconfirmed`: the overview
tells where it stands.
