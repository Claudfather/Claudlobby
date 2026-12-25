### Added — an update says how long the bots were away

An update stops every running bot and starts it again. Until now nothing said how long that took, or which bot the update had to wait for. Now a finished update says both: `3 bots were away 5 to 8 minutes. The longest wait was 3 minutes, for acme/ada to finish its turn.` A bot that it stopped and did not see come back is counted too: `and 1 more has no time`. It is in `claudlobby host update status` as `bots_away`, in `--progress` and `--watch`, and in the log of the updater's job. The record keeps the times of each bot: how long the update waited for its turn, when its stop began and ended, and when its start began and was ready (`status --full`).

The update that installs this change says nothing yet, because the version before it does the stopping. The next one does.
