### Fixed — an update finishes when a bot was stopped while it prepared

An update looks at the bots, prepares, and then stops them. When `bot stop` or `fleet stop` took a bot down in between,
the update stopped half-way: the schedules stayed paused, bots it had already stopped stayed down, and
`host update continue` did not help. Now the update finishes and leaves that bot down. The same holds for a stop with
`--now`.
