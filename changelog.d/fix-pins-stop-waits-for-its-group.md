### Fixed — a stopped `bin/test-local.py --pins` removes all of its files

Stopped with Ctrl-C, the command could leave a `tl-…` folder behind: a process it had
just killed was still writing its last file while the folder was being removed. On macOS
such a process could also miss the signal and go on running. The command now repeats the
signal until none of them is left, for at most 5 seconds, and then removes the folder.
