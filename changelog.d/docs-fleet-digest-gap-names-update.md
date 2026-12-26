### Changed — the fleet digest says which gaps that name an update are still findings (#2810)

`fleet uptime` and `fleet utilization` say which update ran in a stretch without samples. The `fleet-digest` skill now says that such a stretch is normally no finding once it has ended, and that it stays a finding while it has not ended or when it lasted longer than an hour.
