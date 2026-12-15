### Added — Observe schedule and recorder pauses during a managed update (#3449)

`host update status --progress` and `--watch` report observed schedule pauses and unconfirmed Linux timer hold releases. The JSON view also shows the native fence, configuration commit and per-group restoration evidence for the current request. Job success remains unverified until its own work is observed.

`fleet uptime` reports how much unobserved time overlapped verified monitor pauses in the current update. The annotation leaves uptime and coverage unchanged. Missing evidence stays unknown.
