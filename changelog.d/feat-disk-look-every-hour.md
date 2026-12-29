### Changed — A disk that fills up is noticed within the hour (#2484)

`disk-monitor.sh` looked at the disk once a day, at 05:00. A disk that filled up in between was reported the next morning. The job now runs every hour, on Linux and on macOS.

An episode alerts once. It begins above the threshold, 90 % unless you set another, and ends at 5 below it, so a disk that swings around the threshold does not alert each hour. A disk that stays above it is told of again after a day, and the alert then says for how long. An alert that no channel took is sent again at the next look. Where the script can't make its note in `state/`, each look alerts, and the run goes on. A note that is made and stays empty, as can happen on a full disk, counts: the alert then comes once a day, without the words on how long. While no line gets into its log, the job ends with an error at each look, so once an hour.

The bots' folders are still measured once a day, now in the first look after each 05:00. A run before the next 05:00 says when they were measured and in which log the sizes are. `claudlobby host job status` shows the job as "by interval" and names no missed run of it any more. A `schedule` of your own for `disk-monitor` in this host's `system.yaml` stays in force, and the disk is then looked at only at that time. With a daily one, whatever its hour, each look measures the folders.
