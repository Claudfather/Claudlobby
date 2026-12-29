### Fixed — an update takes a later version that changes its own texts and defaults

`claudlobby host update apply` takes a later version again when that version changes a skill, a template, a default or a job. Without this, a computer with a team could refuse nearly every new version. It still asks for clean declarations: edits of a team's own files go in with `claudlobby config apply`.

`claudlobby update` takes such a version too and leaves your own settings as they are. When a new default would change one of them, such as the time of a job, it stops before any bot does and names `claudlobby host update apply` as the way on.
