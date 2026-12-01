### Changed — Linux test shards get the same 40-minute limit as macOS

Each of the four Linux shards now takes 21 to 27 minutes on green runs of `main`, against a limit of 30. On 2026-12-01 a shard on a slower runner passed every test and was still cancelled at 30 minutes; the same shard passed in 28 minutes when run again. The limit is now 40 minutes, as it already is for the macOS shards. A hung shard still fails long before the hour.
