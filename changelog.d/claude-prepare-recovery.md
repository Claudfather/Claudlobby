### Fixed — a preparation interrupted partway is finished by the next one

A killed `prepare` left its working folder in the account's `staging`. Killed before the preparation was published, every later `status` and `prepare` refused with `existing_installation`. Killed after it, `status` read the computer as already in setup's use (`recorded_in_use`, and `setup: in_use` from `update-status`) and `prepare` refused.

Now `prepare` writes a record into that folder before any child runs, and those children keep their temporary files inside it. The next `prepare` removes the folder only when the folder and its record prove it is that preparation's own, then resumes from the receipt. An installation already published is kept as it was. `status` still writes nothing. It reads the computer as the preparation the kill interrupted: `absent`, `incomplete` or `recorded_complete`, where a kill after publication used to read `recorded_in_use`.

`prepare` still refuses a folder without that evidence, anything beside it, or setup's own state, and keeps it. `status` and `update-status` read those as they did before. A computer interrupted before this change has no such record, so it is still refused, unless nothing had yet been written into its folder.
