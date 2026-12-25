### Fixed — the check-in skill states how long a `considered` line may be (#2214)

The record door refuses a line over 200 characters, or a list over ten lines, and the skill never gave the length. It now gives both bounds for `considered`, `unavailable` and `raise.held`.

### Fixed — the backlog read says how many issues it did not read (#2078)

The list looked at the newest issues only; older ones were never seen, and nothing said so. Now `--limit` counts the issues the list keeps: it reads on, newest first, up to 200 issues (or `--limit` when that is more), and says how many it did not read. It names at most `--limit` skipped issues and counts the others. The check-in names the number of unread issues in its record.

### Fixed — the brief no longer gives a fixed bug as the reason it serves no utilization figure (#2106)

The brief still has no utilization figure. Its entry now says so and names `claudlobby --json fleet utilization`, which reports busy share with the time observed.
