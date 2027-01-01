### Fixed — the test of what an update waits for no longer stops at an earlier Git command

It holds the update inside `git update-index` and asks `claudlobby host update status` what runs. It took the first
answer that named any Git command, and once on GitHub that was a short `git rev-parse` just before the held one.
It now asks until the answer names the held one, and is as strict as before.
