### Changed — fewer disk writes while setting up a computer or starting a team

After installing a generated file, the updater records the result and the cleanup it is about to do in one write. It still checks the private working folder and saves the recovery record before removing anything.

For new timers and services, the updater checks every placement and saves the results together before stopping any existing units. If a check fails, the record keeps only the completed checks.
