### Fixed — status no longer calls a running update killed after a Mac's clock was set back

- `host update status` said that an update's run had ended without a reason when the computer's clock had been set back by more than 2 s since the run began, although it was still running. It now knows the run by its process's start time, and looks at that process's age only when the start time differs.
