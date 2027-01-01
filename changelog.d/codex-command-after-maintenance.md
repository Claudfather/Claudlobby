### Fixed — Let a waiting command continue when an update has just finished

A command could report that maintenance was still active if the updater finished between two checks. The command now checks the maintenance record and the runtime lock once more before proceeding. An interrupted update that still has maintenance active continues to block commands.
