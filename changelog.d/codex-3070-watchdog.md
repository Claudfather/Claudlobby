### Added — watchdog recovery checks (#3070)

Disposable runtime canaries can request a worker exit, repeat the fault on each replacement, clear it and run one generated watchdog sweep. Scenarios check recovery, deliberate stop and restart counts against the fixture's private Plane.
