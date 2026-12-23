### Changed — the stored test times are from 2026-12-23

`.test_durations` holds a time for every test but those whose name has an `@`. Before, 5,983 of
21,767 had none, so CI split them between its shards at the average time.
