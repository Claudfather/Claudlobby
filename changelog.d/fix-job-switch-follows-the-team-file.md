### Fixed — turning a team's timed job off or on in the team's file takes effect at the next update

Set `enroll: false` for a job in a team's `fleet.yaml` and the next `claudlobby host update apply` turns it off; set `enroll: true` and the next update turns it on. The update says which jobs it will turn off or on before anything stops, and `claudlobby host update status` says which it did. A job that you removed by hand stays removed.

The team's file decides, also for a job that runs today. A job that is off by default, and that you installed by hand without `enroll: true` in the team's file, is turned off as well. Before you update, set `enroll: true` for each such job that you want to keep. Jobs that are on by default stay on unless the file says `enroll: false`.

The first update that brings this version changes no job yet: this starts with the next one. If a job already says `enroll: true` and does not run, set it to `false`, update, set it to `true` and update again.
