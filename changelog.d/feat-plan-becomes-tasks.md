### Added — `workstream open --plan` turns a plan into a goal with its tasks

`claudlobby workstream open --plan DIR` reads a plan's folder, in the form that `/claudna:forge` writes (clauDNA 0.42.0), and opens a goal with one task for each slice. A task's title has the slice's number and what it waits for, and its request holds the slice's whole text under the plan's name. The goal is shown first, and for each slice its title, how many lines it has and what it waits for. A yes at a terminal records the goal and the tasks. With `--json` or without a terminal the first call only shows, and a second one with `--as-shown` and `--request-id` records them. They are recorded together or not at all, and the same call with the same `--request-id` admits no task twice. `--repo` names the tasks' repository. Another `.md` file in the folder, such as a run log, is left out and named when its name does not begin with a digit.

Nothing is recorded, and every fault is named with its file, when the folder has another form, a slice has no title, slices wait for each other or for one that isn't there, or a slice is over the limit for a task's request. No task is assigned, delivered or started by this command.

`workstream list` cuts a long title before it writes control characters out, and `workstream show` leaves out a merge record that names no project, branch or commit.
