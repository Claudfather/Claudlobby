### Fixed — a test of the `.env` order no longer fails once `start-bot.sh` has changed often enough (#2429)

The test looks in git's history for the version of `start-bot.sh` that had the old lines it copies.
It searched only the newest 60 versions, so about twenty more changes to that script would have
turned it red for everybody, with nothing wrong. It now begins with the oldest version, where new
ones don't make the search longer, and needs no limit.
