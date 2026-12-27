### Fixed — the disk check no longer fails when a bot deletes a file while its folder is measured (#3981)

`disk-monitor.sh` marked such a bot's size "(incomplete)" and ended with an error, so the daily job showed as failed although nothing was wrong. A working bot creates and deletes files all the time. `data-sweep.sh` had the same fault.

Now a file that has gone away meanwhile counts as read: the size is printed as usual, and the job ends well. A folder that can't be read, or that is itself gone, is still marked and still fails the job.
