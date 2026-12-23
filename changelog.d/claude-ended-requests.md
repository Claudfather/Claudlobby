### Fixed — a request nobody can approve any more no longer hides or blocks one that still waits

A merge, deploy, spend or delete that a bot asked for stays on record when its task ends or goes to another bot, though
nobody can approve it then. Such a request counted in the workspace's number of waiting approvals, took a place in its
list, and could push out one that still waits. It no longer does. `task permission list` still shows it, after all the
others and marked, because it can still be declined. Removing a project from a team is no longer refused because of an
unanswered merge request on a task that has ended.
