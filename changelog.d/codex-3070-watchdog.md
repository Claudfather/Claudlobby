### Added — watchdog recovery checks (#3070)

Disposable runtime canaries can request a worker exit, repeat the fault on each replacement, clear it and run one generated watchdog sweep. Scenarios check recovery, deliberate stop and one restart per due sweep against the fixture's private Plane.

The intermittent Linux render keeper event check now runs in the quarantine workflow while #2845 tracks the missing event.
