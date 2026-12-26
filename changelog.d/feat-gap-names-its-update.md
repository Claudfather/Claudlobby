### Added — `fleet uptime` and `fleet utilization` say which update ran in a gap of the samples (#2810)

While an update has the bots stopped, nobody takes their samples, and nothing said why `Observed` was below 100%. Now both
commands list each stretch of more than 10 minutes in which no bot of the team has a sample, with the updates on record that
ran in it, older ones too. With `--bot`, `fleet uptime` lists the gaps of that bot. The list says what ran in a gap, not what
caused it. `--json` has it as `gaps`.

In the text of `fleet uptime` it takes the place of the lines on overlap with the current update. `update_overlap_seconds` in
`--json` is unchanged.
