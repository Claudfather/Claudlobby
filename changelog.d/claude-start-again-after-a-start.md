### Added — a computer whose first start was cut off early can be set up again

"Start again" (`start-again-status` and `start-again` in `host-install-v1.sh`) also takes a computer whose own start was written down and prepared, but stopped before anything of it ran. It removes setup's folder with that start's record and work folder, so that a newer version can set the computer up anew. A start that got further, a team, somebody's own files or a computer in use are refused as before, and nothing is removed then.
