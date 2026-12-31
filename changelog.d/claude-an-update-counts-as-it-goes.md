### Fixed — the line that shows an update counts up while it stops and starts things

At a terminal, `apply` and `continue` show in one line what the update does. That line often said "The update could not be looked at just now" just when units went down or came up, because a look was thrown away as soon as the update had written to its record meanwhile. Now it counts, as long as the same update, attempt and process is at work. An update that ended is judged as before. `host update status --progress` and the website's view of an update gain the same.

Until the first stop begins the line says "Checking everything once more before anything stops." instead of "Stopping: 0 of 18 bots". Bots that were down when the update began are left out of its count. With `--json`, `units` has `running_done`, `running_total` and `begun` for this.
