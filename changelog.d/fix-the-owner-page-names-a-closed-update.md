### Added — the installer script can say that an update closed itself

An update that is refused while it is being prepared, or whose wait for the bots runs out, closes itself, and the update before it is on record again. A page that asked the installer script saw only that older update, finished, and never learned that its own had ended.

- A client that sends `closed_version` 1 with `update-status` now gets `closed`: which update it was, whether it was `refused` or `timed_out`, and when.
- `update` and `update-continue`, asked the same way, answer `closed` where they said `unavailable` or `no_such_request`.
- Without the key every answer is unchanged, so a page that doesn't know it isn't affected. The reason in words stays on the computer: `claudlobby host update status` says it.

The script's bytes change, so a website that pins them must move its pin to use this. All values: `documentation/architecture/owner-ssh-carrier.md`.
