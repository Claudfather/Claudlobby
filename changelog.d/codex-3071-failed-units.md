### Changed — Read unit state and failures directly from systemd and launchd (#3071)

Host supervision and fleet pulse read failures directly from the service manager. Bot start and stop, canary cleanup and managed updates now use the same Python reader for a single unit's state. Interrupted updates keep the reader saved with the request. The committed configuration still determines which units belong to this installation.
