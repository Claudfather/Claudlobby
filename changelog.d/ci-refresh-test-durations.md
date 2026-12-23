### Changed — the stored test times are from 2026-12-23

`.test_durations` holds a time for every Linux test but 78. Before, 5,983 of the suite's 21,767
had none, so CI split them between its shards at the average time. The 78 have a made-up
address or token in their name, which the content check refuses. The step that merges the
times now leaves out every such name by itself.
