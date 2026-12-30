### Added — one command finds the pinned lists a change has to refresh

`python3 bin/test-local.py --pins` runs the tests that hold an exact list or count,
such as the canary bots' expected files, and says where to refresh each one. In one
week those tests stopped 18 of the 35 branches that failed a named test on CI.
