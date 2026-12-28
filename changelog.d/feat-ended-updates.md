### Changed — `host update history` also knows when earlier updates began and ended (#2811)

Until now the updater kept the times of its newest update only. When the next update began, they were gone. Now it writes one
small file for the update before, `state/ended-updates/REQUEST_ID.json`: the two versions, when it began to stop the bots,
when its run ended, and how.

`claudlobby host update history` lists these updates, the newest first, also those that changed only settings. With
`--as-of TIME` it says whether one of them was at work then. For a time before the first of these files that stays "not on
record". `fleet uptime` and `fleet utilization` use the same times for the gaps of the samples, so a gap also names an earlier
update that changed only settings.
