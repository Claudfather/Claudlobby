### Fixed — disk-monitor and data-sweep go on past a bot folder they cannot read in full (#3635)

`disk-monitor.sh` and `data-sweep.sh` ended at the first bot whose `data/` holds a folder they cannot read. The bots after it were missing from the report or were not swept, and nothing in the output said why.

Both now mark that bot's line `incomplete` and go on to the next bot. A delete that fails during `data-sweep.sh --purge` marks its "purged" line the same way; until now it ended the run. The disk alert, its threshold and the files that `--purge` may delete are unchanged.
