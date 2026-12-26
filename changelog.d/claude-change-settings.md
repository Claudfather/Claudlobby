### Changed — The workspace's list of projects offers only what a team can be given

`setup/projects` lists the repositories that a change of a team's projects takes, by the same check. A team whose
file isn't under `local/` is listed too, with `team_file_elsewhere` as the reason why it can't be changed there,
and a list that is written on one line or with an anchor reads as `team_file_edited`.

### Fixed — A project change that was taken on is no longer told as cancelled

When the run is stopped just after the computer took the change on, it ends as `change_unconfirmed`: the overview
tells where it stands.
