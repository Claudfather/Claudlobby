### Fixed — the runtime scripts start Python in its isolated mode

A runtime script that hands Python its program on the command line or on standard input now starts it with `-I`, so that a start depends on nothing but the script. `_editable_project_locations`, which finds the checkouts that `notify-behind.sh` and `update-siblings.sh` look at, adds the user's own packages itself, because the isolated mode leaves them out: both scripts look at the same checkouts as before. A test holds every such start in the runtime scripts to it.
