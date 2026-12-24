### Changed — Read failed units directly from systemd and launchd (#3071)

The failed-unit scan used by host supervision and fleet pulse reads the service manager directly. The committed configuration still determines which units belong to this installation.
