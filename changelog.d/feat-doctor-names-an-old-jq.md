### Added — `host doctor` names a jq older than 1.6

The hooks need jq 1.6 or newer. `claudlobby host doctor` has a new `jq` line
for the `jq` they find, on the `PATH` that a bot's start builds: it warns about
an older one, or one whose version it cannot read.
