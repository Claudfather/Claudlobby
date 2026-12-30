### Changed — An update stops and restores a computer's timed jobs in one go

While an update runs, every timed job of a computer stands still: its timer, and the service that the timer starts. On
Linux the update stopped each of them by itself, and later brought each back by itself, and each time the service manager
read all its files again. Now it stops the timers with one call, then their services, and brings them back the same way,
so an update, a team's start and a change to a team are through sooner. What is looked at before and after stays: each
unit must be as it was when the update was prepared, must be seen down before anything changes, and no job runs as
catch-up. A unit that isn't seen down or back after such a call gets a turn of its own, as before, and so does each one
after an update that was cut off in the middle. Bots, the workspace's own service and everything on a Mac still go one by
one.
