### Changed — Coverage for stopped and missing workers (#3070, #2243)

Removed the duplicate shell rehearsal for stop records and missing units. The public canary scenarios check delivery and recovery, and the Linux test verifies that the manager receives one failed-unit alert across two sweeps.
