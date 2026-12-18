### Changed — offline checks for a stopped worker (#3070, #2243)

The canary checks that an intentional stop sends no alert to the manager. A second roster without a stop record must still alert the same manager about its missing unit.
