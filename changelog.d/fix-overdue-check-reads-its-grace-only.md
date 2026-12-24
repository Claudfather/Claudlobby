### Fixed — the overdue check reads no further back than its grace

For a row past its deadline the watchdog looks up the bot's last progress, and only one inside the grace (45 minutes by default) can defer that row. The read still went through every event the bot ever acted and every system event about it, twice in each sweep. It now seeks the grace's own window. Which rows are overdue, and when they page, stays the same.
