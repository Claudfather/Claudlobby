### Added — Offline checks for the permissions ladder (#3070)

The tests check which Bash grants, path restrictions and write-tool restrictions
reach a worker's composed settings. They also verify that sibling protections
remain in place. The live rehearsal still checks how Claude Code applies the rules.
