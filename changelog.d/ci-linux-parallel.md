### Changed — CI's Linux test shards run four tests at a time (#3633)

Each Linux shard ran its share of the suite one test at a time on a four-core
runner and took 30 to 32 minutes at the median, against a 40-minute limit that a
slow runner could pass with every test green. The shards now run four tests at a
time, as the macOS shards run three. The times that refresh `.test_durations` now
come from the shards' JUnit reports, because pytest-split cannot store times when
tests run in parallel.
