### Changed — the stored test times are from 2026-12-23

`.test_durations` holds a time for every Linux test but 11. Before, 6,034 of the suite's 21,814
had none, so CI split them between its shards at the average time. The 11 have a made-up
address or token in their name, which the content check refuses. The step that merges the
times now asks that check which names to leave out, instead of leaving out every `@`.
