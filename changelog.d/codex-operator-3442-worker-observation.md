### Fixed — Verify an updater that starts between Linux status reads (#3442)

After systemd acknowledges a start, the updater checks its binding once more if the worker starts between observations. It never sends a second start. If the definition changes or the reads still disagree, check the original request with `host update status`. The worker may already be running.
