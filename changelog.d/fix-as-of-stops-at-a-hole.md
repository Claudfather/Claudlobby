### Fixed — `host update history --as-of` does not say "no update" where one can be missing (#2811)

After an update to an older version, that version's updater runs the next one, and it does not keep the times of the update
before. Such an update is missing in the list, and `--as-of` said for its time that none was at work. Now the command compares
the versions: where an update starts from another version than the one before it ended with, the time between the two is "not on
record". A change by hand between two updates has the same answer.
