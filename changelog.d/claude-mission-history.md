### Added — a mission change can be taken back

The host now keeps the mission each change replaces. `claudlobby config mission history` lists the earlier ones, with who
changed them and when, and `config mission preview` and `recompose` take `--earlier ID` to go back to one, whole, including
to no mission. Missions replaced before this version were not kept.

### Fixed — a typed mission may hold what a goal may

Joined emoji and non-breaking spaces are no longer refused.
