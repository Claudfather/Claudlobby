### Changed — the fleet digest no longer treats a gap that names an update as a finding (#2810)

`fleet uptime` and `fleet utilization` say which update ran in a stretch without samples. The `fleet-digest` skill now says that such a stretch is no finding, because the update stopped the team.
