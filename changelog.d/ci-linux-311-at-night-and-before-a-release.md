### Changed — the Linux tests on Python 3.11 run at night and before a release

Main's runs after merges have Linux 3.10 and the Linux harness. The nightly and every release run still have everything,
Linux 3.11 included. A run of main now also turns red when a part it should have was skipped.
