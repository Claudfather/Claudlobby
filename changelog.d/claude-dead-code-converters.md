### Removed — the memory and lessons converters (#2959)

`claudlobby migration memory` and `claudlobby migration lessons`, the one-time converters from the pre-Claudlobby layout, are removed with their tests. Both now return the usage error 2. `migration status`, `migration workstreams` and `migration workstream-backfill` are unchanged. The per-note verdicts that the lessons converter held are now recorded in `library/lessons/README.md`.
