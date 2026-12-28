### Fixed — a team's timed job is switched on only by a real `true` (#4149)

`defaults.jobs.<job>.enroll` in a team's file was only asked whether it is empty. A quoted `"false"` switched on a job that is off by default, for example the weekly restart of the workers, and `null` switched off a job that is on. `config validate`, `generate` and an update now refuse every value but `true` and `false`, and name the team's file, the setting and what to write. Reading the file is unchanged.

A computer that runs with such a line has its next update refused until the line is fixed. Nothing is stopped and the computer stays at its version. Write `true` or `false` without quotes, or leave the line out for the job's own default, then run `claudlobby host update apply`. Before you choose, note what the job did until now: a quoted `"false"` or `"true"` had it on, and `null` or `0` had it off.
