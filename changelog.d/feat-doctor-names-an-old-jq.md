### Added — `host doctor` names a jq older than 1.6

The hooks need jq 1.6 or newer. `claudlobby host doctor` has a new `jq` line:
it warns about an older `jq` on `PATH`, or one whose version it cannot read.
