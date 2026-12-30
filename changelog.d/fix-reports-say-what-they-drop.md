### Fixed — a report given `--pr` twice is refused (#2192)

The second `--pr` took the place of the first, and nothing said so. A report names one pull request, and the refusal says
so; `--artifact` and `--issue` still take as many as you give.

### Fixed — a report can no longer point at a file in a bot's own folder (#2182)

`--artifact` took a `file://` URL into a bot's folder, which no reader of the report can open. It is refused now, and the
refusal says what works: the `file:///` URL of a file in the team's `shared/` folder, or a pull request or issue URL. A
report that is on record with such a URL can still be read, and its notice sent again.

### Changed — a report whose notice is not confirmed yet answers `notification_unverified` (#2225)

A report is recorded, and then its manager is told. When no receipt came within ten seconds, the command answered
`notification_failed`, though the notice had mostly arrived. The new code says that it is not known yet.
`notification_failed` is left for a notice that was refused, came damaged or was not attempted. The exit code stays 5.
