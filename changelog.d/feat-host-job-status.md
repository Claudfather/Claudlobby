### Added — `claudlobby host job status` shows which timed jobs were missed (#1597)

For each daily and weekly job it shows when the job was last planned to run, when it last ran and whether the run was missed, for example while the computer was off. `claudlobby host doctor` adds a `job runs` line. Both only read. A row never says a job ran unless the service manager says so: after an update the rows read "not known" until each job's next run. On a Mac every daily and weekly job reads "not known": no last run is on record there. The Mac part is tested on made-up files only.
