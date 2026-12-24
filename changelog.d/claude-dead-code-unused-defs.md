### Removed — the unused drift module and three unused definitions (#2965)

`claudlobby/diff.py`, its drift and manifest-header helpers and the tests that only exercised them are removed: nothing in the package, the scripts or the harness imported them, and `claudlobby config diff` is implemented in `commands/releases.py`. Also removed: `refuse_unreachable` in `commands/_helpers.py`, `CHECKIN_ROWS_SQL` in `plane/queries.py` and `_CONTINUATION_GLUED` in `harness/vault-git-base-rate.py`. No command, output or behavior changes.
