### Added — `host doctor` names a key or credential file in a vault's repository (#1968)

For each repository that holds a vault the checked fleet's bots are wired to, a `vault key files` line names the files that are named like a key or credential file and are committed, are staged, or are new and not ignored. It goes by the names `project look` knows and opens no file; the files of a nested repository are not covered. It only warns and changes nothing. With a Claudron older than 0.11.0 it also says that the next vault sync would commit a waiting file.
