### Added — canary manager input checks (#3070, #2120)

The legacy pulse canary can simulate a manager that ignores typing. Check that two alerts cause one failed push and both reach its replacement without waiting for the retry interval.
