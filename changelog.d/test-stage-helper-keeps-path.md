### Fixed — tests on a Mac no longer lose tmux partway through a run

A test helper runs the update's connectors stage inside the test process. That
stage sets `PATH` for the rest of its process, and on a Mac the new `PATH` had no
Homebrew folder: every later test in the same worker failed to find tmux and
coreutils. The helper now puts `PATH` back, as the end of a real stage's process does.
