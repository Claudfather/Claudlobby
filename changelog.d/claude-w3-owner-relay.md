### Changed — Linux setup hardening: Serve reaches the owner service through a root-owned relay socket

System tools in `linux-system-v1.sh` now installs two system units for the selected account: a socket at `/run/claudlobby-owner-<uid>.sock`, owned by root with mode 0600, and a relay service that runs as that account and connects to its owner service. It then reloads the system manager and enables the socket. The proposal carries a `relay` block (state `install`, `partial` or `present`) and says so in its disclosure. The Serve step publishes that socket instead of the owner socket and replaces the previous route for the same home. It refuses `relay_unavailable` until:
- the relay's unit files are exactly as written;
- the manager has loaded them with no reload pending;
- the manager reports the expected account, limits, target and socket settings (checked after the reload and before the socket is enabled, so a drop-in or another fragment is never started);
- the socket is enabled and active.

An install that stopped after one file resumes as `partial` and writes only the missing file. Files written but never loaded are reloaded before the socket is enabled. A computer that already finished System tools runs it again to install the relay, then runs the Serve step. `host-install-v1.sh update-status` checks the same route, so a computer still on the previous route reads `differs`. The bundle's payload limit grows to 81920 bytes.

### Fixed — an uncertain earlier Serve request no longer blocks later setup after the route moves

A Serve request whose reply was lost stays uncertain and is never sent again. The first later request that observes its exact route on the same account, node and profile now records that observation in the earlier receipt (`reconciled`). Later requests are then not refused because of it, including after the move to the relay. Status reports the observation. A restart of the Tailscale daemon does not stop the earlier request's route from being recognised. A request whose route was never observed still refuses with `prior_operation_uncertain`.
