### Fixed — the cold-start harness forgets a folder it deleted

`coldstart-harness.sh prepare` empties only a folder it made itself, which it knows by path
and inode. It kept the entry of a folder it had deleted, and Linux can give that inode to
the next folder, so a folder put at the same path could be emptied. `prepare` now drops
every earlier entry for the path first. It also checks the exact path it deletes, and
refuses one with a newline. A folder deleted by hand stays on the list until the next
`prepare`.
