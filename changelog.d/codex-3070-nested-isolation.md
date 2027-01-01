### Changed — Nested fleet and socket checks (#3070, #414, #602)

One isolated two-bot test now checks that the manager survives the loss of a worker’s tmux server and that the Plane records both the missing session and the failed send. The path tests also check host discovery of nested bot directories.
