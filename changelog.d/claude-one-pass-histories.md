### Fixed — the list of waiting approvals stays fast on a computer with a long record

Listing approvals walked the computer's whole record once for each approval. With 100 approvals and 100,000
records that took 4.6 seconds, and with more of either the answer a website reads could run out of time. It is
now one walk for the whole list (0.1 seconds for the same record), and the same for one task's approvals.

### Fixed — the projects answer names a team it could not read

`setup-projects` left out a team whose declaration or folders could not be read, so a screen showed fewer teams
and nothing else. It now names those teams in `unread`. When the record of a change to a team's projects cannot
be read, each team's `change` says `unknown`, as `setup-state` already does, instead of `none`.
