### Changed — Bridge startup alert checks (#3070, #453)

The Python suite now checks the alert recorded in Plane when a configured Telegram bridge has no poller. The alert describes a restart by the watchdog only when automatic recovery is enabled. These cases replace five checks in the shell validation harness.
