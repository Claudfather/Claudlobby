### Fixed — the cold-start harness no longer takes someone else's folder for its own

`coldstart-harness.sh prepare` empties only a folder it made itself, which it knows by path
and inode. It kept the entry of a folder it had deleted, and Linux can give that inode to
the next folder. A folder put at the same path could then be emptied. `prepare` now drops
every earlier entry for the path first, also when the folder was deleted by hand.
