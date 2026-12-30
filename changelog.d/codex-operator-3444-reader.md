### Added — Configuration reader compatibility checks (#3444)

An internal experiment checks whether changed inherited job schedules and
missing evidence can be detected across configuration generations. Existing
installations continue to read and publish the same configuration format.
