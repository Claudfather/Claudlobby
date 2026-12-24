### Changed — Shorten the Plane and host-install tests

The Plane write contention test uses short waits while it holds a real database
lock and checks the event saved to disk. Host-install tests share the Git
source and wheel while creating a fresh installation for each case.
