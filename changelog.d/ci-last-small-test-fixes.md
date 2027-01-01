### Fixed — tests that failed on a busy machine, and what a Mac's tests take

Two tests no longer fail when the machine is slow: one held the host check to three seconds, and one hoped to write files
and Git's index within the same second. Five tests that only run where zsh is installed are back on every pull request's
Mac job, and the nightly's Mac parts count the tests that only a Mac can run with their real times. The
observability guide says that a bot known to have no Telegram token does not wait for its bridge.
