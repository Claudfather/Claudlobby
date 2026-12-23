### Fixed — a stopped `bin/test-local.py --pins` removes all of its files

Stopped with Ctrl-C, the command could leave a `tl-…` folder behind: a process it had
just killed was still writing its last file while the folder was being removed. It now
waits until those processes have ended.
