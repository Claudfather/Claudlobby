### Fixed — a stopped `bin/test-local.py --pins` removes all of its files

Stopped with Ctrl-C, the command could leave a `tl-…` folder behind: a process it had
just killed was still writing its last file while the folder was being removed. On macOS
such a process could also miss the signal and go on running. The command now repeats the
signal until none of them is left, for at most 5 seconds, and then removes the folder.

### Fixed — a test that changes PATH no longer breaks the tests after it

On macOS, tests that start an update left a PATH without Homebrew's programs, and
the later tests in the same process could not find `tmux`. The PATH is now put back.
A test that leaves PATH changed now fails itself, with the PATH before and after.
