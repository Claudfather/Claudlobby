### Fixed — a request nobody can approve any more no longer hides or blocks one that still waits

A merge, deploy, spend or delete that a bot asked for stays on record when its task ends or goes to another bot, though
nobody can approve it then. Such a request counted in the workspace's number of waiting approvals, took a place in its
list, and could push out one that still waits. It no longer does. `task permission list` still shows it, after all the
others and marked, because it can still be declined. Removing a project from a team is no longer refused because of an
unanswered merge request on a task that has ended.

### Fixed — a team whose tasks can't be read no longer hides the other teams when it has the 200 newest

The task board of every team answered nothing when all the tasks on its page belonged to such a team. It now names the
team, shows its tasks as unresolved, and leads on to the older ones. It still refuses when no team can be read, and when
that team is asked for alone.
