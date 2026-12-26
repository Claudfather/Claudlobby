### Changed — `host update apply` stops no bot when there is nothing to do

`claudlobby host update apply` without a commit stopped and started every bot, also when nothing was new. Now it looks
first. When there is no newer version, no file would change, and no running bot started before something it reads only at
its start last changed, such as a `.env` file, it says "Nothing to do" and ends with exit status 0. A script gets the same
answer as JSON. Whatever can't be seen counts as something to do, and the update then goes on and names the reason. With
a commit, `apply` always runs, so `claudlobby host update apply FULL_COMMIT` restarts every bot on purpose.
