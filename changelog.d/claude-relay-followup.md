### Fixed — Linux setup hardening: the relay install recovers from one more stop, and starts the configuration it checked

- System tools writes each relay unit file under a temporary name and then links it to its own name. If it stopped between the two, the unit file kept a second name, and every later System tools and Serve step refused `relay_custom`. The next proposal now reads that as `partial`, removes the temporary name, keeps the file and goes on. A second name that no stopped run explains is still `relay_custom`.
- System tools now enables the socket without starting it, reloads, checks the units as the manager loaded them, and only then starts it. So the configuration it checked is the one that starts. If that check refuses, it disables the socket again.
- The readiness probe no longer reports `uncertain` for an earlier Serve request that the leaf has reconciled. The leaf already admits new requests beside it.
- Documented: status's `context_continuity_observed` compares the whole binding, the daemon included, so it reads `false` beside `reconciled` after a daemon restart.

The leaf's pinned hash changes, so the website takes this with its next pin.
