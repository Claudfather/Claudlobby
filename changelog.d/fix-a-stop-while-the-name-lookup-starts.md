### Fixed — stopping the owner service also ends a Tailscale lookup that was still being started
Stopping the owner service while it was starting a Tailscale lookup for this computer's name could leave that lookup running. The service now ends it. Under systemd the unit's whole group was cleared anyway.
