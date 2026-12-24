### Fixed — turning a team's timed job off or on in the team's file takes effect at the next update

Set `enroll: false` for a job in a team's `fleet.yaml` and the next `claudlobby host update apply` turns it off; set `enroll: true` and the next update turns it on. The update says which jobs it will turn off or on before anything stops, and `claudlobby host update status` says which it did. A job that you removed by hand stays removed.

This starts with the update after the one that brings this version. If a job already says `enroll: true` and does not run, set it to `false`, update, set it to `true` and update again.
