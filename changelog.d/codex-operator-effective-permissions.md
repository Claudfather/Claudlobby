### Changed — Compare the permission mode each renderer selects

The read-only configuration trial now detects an inherited permission mode
change and distinguishes the standalone skip flag from an explicit mode.
Older snapshots and ambiguous launch flags leave the comparison unknown.
