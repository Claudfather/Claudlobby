### Added — a key that is a file is replaced with one command (#3401)

- `claudlobby connector keys set NAME --file PATH` takes the file itself for a key whose name ends in `_PATH`, such as a
  GitHub App's private key: it tests the file, saves a copy for this user only and offers the restarts. Until now `--file`
  was refused for such a name.
- For such a key, also with a path that you type, `set` now says whether the old one can go. It looks for the old file's path
  and for what was in it. A bot that was started with the old file counts as having its key until it restarts. No file is
  deleted: the last lines name the older ones that are still there.
- `connector keys set` and `remove` look in this account's settings for a GitHub App too.
