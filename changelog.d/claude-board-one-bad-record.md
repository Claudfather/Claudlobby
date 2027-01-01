### Fixed — one team's unreadable record or one endless title no longer takes every team's board away

When one team had a task record that could not be read, the overview and the task board of every team at once answered
nothing at all. Now the board names that team, shows its tasks as unresolved and the others as usual, and the overview
gives null for that team's `attention` and `overdue`, with the reason in the new `attention_reason`. A total that would
leave a team out is null too. The team's own board still says that it cannot be read. A task title with a very long run of
spaces could keep the viewing service busy for minutes, with every other read waiting. It now takes time in step with its
length.
