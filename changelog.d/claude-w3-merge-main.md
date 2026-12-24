### Fixed — Website setup reads the whole update record again after main's compact `host update status`

Main's `host update status` prints a compact record unless it is given `--full`
(#2914), and it leaves out the unit progress and health errors. The setup script's
update-status read and the setup command's wait for the original update both read
the whole record, so on the merged line they reported an unfinished update as
unavailable and a failed start as healthy. Both now ask for `--full`. An updater
installed before #2914 has no `--full`: the setup script asks again without it,
and that updater prints the whole record.
