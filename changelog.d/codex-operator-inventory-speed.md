### Changed — Faster live bot inventory

On Linux, `bot list` batches native service reads across the selected fleets. Linux and macOS reuse verified unit bytes and check simple private sessions directly. An incomplete inventory still identifies unknown sessions and exits with status 6.
