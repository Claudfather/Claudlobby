### Fixed — a plane daemon test no longer fails when it looks between two steps

`test_a_cooldown_batch_lands_through_the_daemon_under_the_capture_policy` failed
when it looked for the staged file as soon as its row was there. The daemon commits
the row first and then removes the file, so the test now waits for the removal.
