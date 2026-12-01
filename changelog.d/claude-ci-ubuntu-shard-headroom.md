### Changed — CI shares the suite evenly again, and Linux shards get 40 minutes

`.test_durations`, the file pytest-split uses to share the suite between the four shards of each platform, was last refreshed from Linux times on 2026-12-01. That refresh left macOS shard 4 at 32 to 40 minutes on `main`, against a limit of 40, while the other shards took 16 to 30. One test in shard 4 takes 129 seconds on macOS against the 5 recorded. The file now holds macOS times again, from the newest green run on `main`, as `documentation/test-suite.md` says to. Measured against that run's times, the macOS shards come to about 25 minutes each.

The Linux shards' limit is now 40 minutes, the same as on macOS. They took up to 28 minutes on `main` against a limit of 30. On 2026-12-01 a shard on a slower runner was cancelled at 30 minutes after every one of its tests had passed. A hung shard still fails at 40 minutes.
