### Added — the task reads say what a team works toward

`GET /api/tasks`, and the same read for a connected page, now has `goals` when one team is named: the goals that somebody
opened by name (`claudlobby workstream open`) and that are still open, newest first, each with who set it, how many tasks
it holds, how many are done and which are open. A task's own workstream, which every task gets, is not one of them. They
come with the first page only. `GET /api/tasks/ID` has the `goal` that the task is part of, also once that goal is
closed. A computer that was not updated leaves both out.
