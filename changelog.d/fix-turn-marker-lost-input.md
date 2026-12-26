### Fixed — on a Mac with several busy bots, a turn's start or end is no longer missed

turn-marker: on macOS the hook could take its input for closed when several hooks ran at the same moment, and then recorded nothing. So a summary or a restart message could come at the wrong time. It now checks its input in a way that other processes cannot disturb. Existing bots get this with the next update.
