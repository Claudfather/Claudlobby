### Changed — `message list` and the clean-up of old samples read only the part of the record they need

`claudlobby message list` read every message on record for each call, and the nightly clean-up of old samples (`plane prune`) looked at every sample twice. Both now find by the record's own numbers where to begin or end, as the reads of heartbeats and the clean-up of old system events already do. Where the recorded times are right, the answers are the same. Where a clock was wrong, a message can be missing from the list, and an old sample can wait for a later run.
