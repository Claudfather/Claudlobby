### Changed — CI runs the Linux harness on two runners (#3633)

The Linux `harness` job took 47 minutes at the median and up to 53, against a
60-minute limit. Its tests now run in two jobs, each one test at a time on its own
runner, and `harness` is the gate that checks every harness test ran exactly once.
