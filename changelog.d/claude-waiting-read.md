### Added — one read lists everything that waits for a person, across every team

`GET /api/waiting` answers each waiting request (merge, deploy, spend, delete) and each question a bot raised, oldest
first, for one team or for the whole computer, with who asked, when and on which task. Until now a connected browser had
only the task board, which holds the newest 200 tasks and says that something waits without saying what, so an old request
could drop out of sight. A team that could not be read in full is named, so an empty list is never a guess. The read
changes nothing and answers nothing. On the command line `task permission list` and `inbox` come nearest, one team at a
time. A team that never asked for anything no longer costs a walk over its whole history in any list of waiting requests.
