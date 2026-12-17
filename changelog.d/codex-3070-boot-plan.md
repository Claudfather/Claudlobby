### Changed — boot-strand sampler (#3070)

The sampler now validates arms and plans boots in Python, with one warm-up per run. To replay the settle or trace order, use the seed printed at startup, including any leading zeros. The numeric `arm_seed` field loses those zeros.
