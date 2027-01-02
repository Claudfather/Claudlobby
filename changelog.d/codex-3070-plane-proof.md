### Changed — Plane durability rehearsal on Linux (#3070)

The Python rehearsal starts an isolated Plane daemon, checks which reader
holds the write-ahead log open and compares the client's acknowledged event
IDs with the ledger after the daemon dies. It rejects spooled replies and
insufficient samples. This measures process failure only.
