### Fixed — Two fleets can queue the same request ID for one bot (#4017)

When two fleets used the same request ID with `--when-idle`, the second send could discard the first message.
Retrying an interrupted send now replaces only its own waiting copy and leaves unreadable copies alone.
