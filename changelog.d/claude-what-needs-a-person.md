### Added — a workspace can say what a person has to put right on a computer

Two new reads for the signed-in owner. `keys` lists the keys and sign-ins that don't work, as the hourly check
recorded them: one row for each key and place, with the teams and bots that need it, since when, and what puts it
right. `jobs` lists the installation's own jobs, and its teams', whose last run failed or that keep starting again. Both
have names, kinds and times only, never a value or a line of a log, and both say when they can't tell. They change
nothing and add no job. The [front-end contract](documentation/architecture/front-end-contract.md#reads) has their answers.

One task's read now also has what each bot is asked to do: every assignment has a `brief`, the text of the message that
brings it, or null when the whole text isn't on record or doesn't fit.
