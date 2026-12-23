### Fixed — a test that changes PATH no longer breaks the tests after it

On macOS, tests that start an update left a PATH without Homebrew's programs, and
the later tests in the same process could not find `tmux`. The PATH is now put back.
A test that leaves PATH changed now fails itself, with the PATH before and after.
