### Added — the branch `tested` names the newest version that passed every test

After each release run the id of main's newest commit with a green `release tests` is written into the file `version`
on the branch `tested`. `git fetch origin tested && git show FETCH_HEAD:version` shows it. Nothing reads it yet.
