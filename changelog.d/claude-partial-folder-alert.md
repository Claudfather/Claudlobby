### Fixed — disk-monitor and data-sweep go on past a bot folder they cannot read in full (#3635)

`disk-monitor.sh` and `data-sweep.sh` ended at the first bot whose `data/` holds a folder they cannot read. The bots after it were missing from the report or were not swept, and nothing in the output said why.

Both now go on to the next bot and exit 1 at the end, so the failed job still raises its alert. `data-sweep.sh` names each folder it could not read or could not delete from, also in the `script_error` event, and its "purged" number is now the files really deleted. The disk alert, its threshold and the files that `--purge` may delete are unchanged.
