### Changed — main's Linux tests start at most once an hour

After a merge they started as soon as the run before had ended: 43 runs in 17 hours on 2026-12-24, where one an hour makes 18.
Now a run starts at the earliest an hour after the start of the one before it, always on the newest commit, and the last merge
of a burst gets one too. Starting one by hand still works at once. The nightly and release runs stay as they are.
