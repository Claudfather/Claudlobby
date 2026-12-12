### Added — a team start adds the first team to a started computer

A computer started with no team can now get its first team once Claude is linked there, through two entry points in `claudlobby/plane/team_start.py`. Both pass the operator gate first, and refuse a computer that is not started, has Claude unlinked, already has a team, has an update in the way, or was set up by today's guided setup.

- `plan_team` composes the team `first_team_source()` names for the person's goal. It keeps the exact team-file bytes and every input they were made from in one plan row, and composes the card from those bytes, so the card shows the goal word for word. A plan writes nothing under `local/` and records no update.
- `start_team`, after the card's yes, checks that the plan is unexpired and its inputs unchanged (`preview_lapsed`). It then runs the updater's addition: the update record, the start's row keyed on its request id, the team file, a render checked against the plan, the project folder (`project_exists` when it was taken), and dispatch. It answers at once and never waits for the updater.
- Once the addition is healthy DONE, the setup finish runs for the team start as it does for a card-approved Launch: messages on for that one team under the card's name, and the card's goal sent once to its lead. The computer's own finish may run it without a terminal. The owner rule's one exception now names a Launch or a team start whose card was approved with the messages mark, and the finish applies only what that card showed, once.
- `start_state` reads `team_added` for a computer whose first team a team start added, from the addition's dispatch on. An addition never handed to the updater leaves it `started`. The computer run treats `team_added` as `started`, and the Claude link accepts it.
- The parts read adds a top-level `revision` and `team.start`: `none`, `planning`, `planned`, `launching`, `goal_unsent`, `failed` (with core's line and the request id) or `running`.
- Today's guide refuses Preview and Launch on a started or `team_added` computer with `use_team_run`.
- `first_team_source()` is the one place that names the first team's template, team and project folder.
