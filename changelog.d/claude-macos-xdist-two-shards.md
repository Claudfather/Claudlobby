### Changed — macOS CI runs in two shards, three tests at a time

The macOS supported-platform suite now runs in two shard jobs under pytest-xdist (`-n 3`) instead of four serial ones, so a full run holds three of the account's five macOS slots instead of five. Linux stays four serial shards. `MACOS_TEST_SPLITS` sets the macOS count beside `TEST_SPLITS`. pytest-split cannot store times under xdist, so the `test-durations` artifact is now merged from the Linux shards. `pytest-xdist` joins the `dev` extra; nothing passes `-n` by default.

`test_provider_signin_table_from_before_the_refusal_detail_gains_the_column_and_still_works` is quarantined (#3425): on macOS a provider child that exits just before teardown reads as `child_quiet_unproven`.
