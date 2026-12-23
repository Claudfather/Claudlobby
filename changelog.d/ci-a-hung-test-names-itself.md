### Changed — a hung test prints where it hangs

A test that is still running after 5 minutes prints the stack of every thread, and
fails nothing by it. A push to main now stops its `pytest` job after 90 minutes
instead of 180. The nightly keeps 180: it runs the suite in one process.
