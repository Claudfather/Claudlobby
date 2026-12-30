### Fixed — the check for idle workers sees the reports of today's commands (#2389)

The check, which a team switches on with `OBSERVABILITY_UNASSIGNED_CHECK`, lists workers whose newest report ended their
work and who got nothing new since. It looked a report's status up under the name that the old reporting script used, so
it passed over every worker whose newest report was recorded by the commands. It now finds the status the way
`fleet reports list` does. A team that has the check on may get its first alerts from it.
