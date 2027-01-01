### Added — what your teams finished since a given moment, in one list

`claudlobby task list --state completed --since TIME` lists what a team finished at or after that time, newest first, with
the words each result was recorded with. The new read `GET /api/finished?since=TIME` gives a connected browser the same for
every team on the computer, with the links in each report and the review where one was recorded. `--state failed` and
`cancelled` work too. The time carries its own zone, so "today" starts where the person is. A team that could not be read
is named, so an empty list is never a guess. The read costs what ended since that time, not the team's whole history.
