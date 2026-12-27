### Fixed — two teams no longer pick the same workstream ID

A workstream ID is one for the whole computer, but `workstream open` looked only at its own team's IDs when it picked one. A title or `--id` that another team had used, archived or not, ended as "recording unconfirmed". It now looks among every team's IDs: a title gets the next free one, and a taken `--id` is refused with "workstream ID is already taken; choose another --id", also for an ID of your own team. Each team still lists and counts only its own workstreams (#4151).
