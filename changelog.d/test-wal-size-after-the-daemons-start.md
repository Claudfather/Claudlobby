### Fixed — a test of the recorded WAL size no longer measures while the daemon starts

`test_the_wal_size_is_recorded_once_a_plane_exists` ran the host probe as soon as the daemon's socket was there, while
the daemon could still be writing its startup record and query statistics. On a slow machine it then read the size of
those writes instead of 0. The tests that run the probe beside a daemon now wait for the daemon's answer, which comes
only after them.
