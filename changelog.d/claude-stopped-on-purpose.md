### Added — the `presence` read tells a bot stopped on purpose from one that crashed

A bot that `bot stop` stopped reads `stopped`, with `stopped_since` and `stopped_by`. One whose session died reads
`down`, as before. A stop record that can't be read gives `unknown`: nobody can tell which it was. `counts`, here and in
`overview`, gains `stopped`.

### Fixed — a badly damaged stop record no longer stops the commands that read it

`bot stop`'s record, nested deeper than Python reads, raised an error in its readers. It now reads as damaged.
