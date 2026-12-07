### Fixed — a dry run prints a cursor whose saved pass time no date can hold (#3283)

`claudlobby fleet compactions record --dry-run` over a cursor whose saved pass time is a number no date can hold, as a hand-edited cursor file can carry, stopped with an internal error and exit 1, while a plain pass over the same cursor works. The dry run now reads that time as null, as it already did for a value that is not an integer, and prints the row.
