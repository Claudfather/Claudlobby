### Added — `host doctor` says how the last sync of the shared notes ended (#1650)

For a vault that syncs through git, the `claudron-loop` line now begins with how long ago its last sync was recorded as
ok. When the last try reported a problem, the line warns and says how long ago that was, when a sync was last recorded
as ok, and what to run: `claudron sync --vault PATH` tries again, which commits and pushes, and names what is still
wrong. Where the branch has no upstream, as with notes kept on one computer, the line says how the last try ended and
does not warn. A vault with no record of a sync says that.
