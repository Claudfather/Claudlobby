### Fixed — `host update history --as-of` does not say "no update" where one can be missing (#2811)

After an installation was set back by hand to an older version, that version's updater runs the next update, and it does not
keep the times of the update before. That update is missing in the list, and `--as-of` said for its time that none was at work.
Now the command compares the versions. Where an update starts from another version than the one before it ended with, every time
before that update which no listed update covers is "not on record". A change by hand between two updates has the same answer.
