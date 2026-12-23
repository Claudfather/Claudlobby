### Changed — Startup timeout alerts (#3070, #533)

The pulse tests now check that two startup timeouts trigger a shared alert while a single timeout stays off the page. The shell validation harness no longer creates two extra fleets for these checks.
