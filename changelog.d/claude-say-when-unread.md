### Fixed — a computer that can't read its own records says so, not "nothing"

What a website reads about a computer said 0 teams, 0 approvals waiting or "nothing started" when the
computer could not read the file or the records behind it, so a bot could be waiting for a person who was
told that nothing was. `setup-state` now answers null for `teams` and for `team.requests_waiting` when they
can't be told, and `unknown` for `team.start` and `team.projects_change`. `setup-requests` names the teams it
could not read in full in `unread`, and still lists what it could read. In `setup-projects`, a team with more
than 20 projects says so in its own `more`. A computer with nothing yet still answers 0 and `none`. A change
to a team's projects now refuses while the computer can't say whether a team start is being planned, and
removing a project refuses while a request that waits on it might be unread. `task permission list` says when
it could not read some requests, in its text and as `unread` in `--json`, instead of leaving them out or
refusing the whole list. A team with more than 1,000 approvals on record says that there are more only when
one of the older ones may still wait.
