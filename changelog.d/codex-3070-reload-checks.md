### Changed — Idle and busy reload checks (#3070)

The public canaries now cover the reload submissions previously checked in four extra shell sessions. The Python watchdog tests verify that a busy bot keeps its pending reload whether it shows an active turn or just made a tool call.
