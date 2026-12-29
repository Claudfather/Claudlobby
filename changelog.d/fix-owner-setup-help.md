### Fixed — The help page of `host owner setup` prints under every supported Python

Under Python 3.10, under 3.11 before 3.11.9 and under 3.12 before 3.12.3, `claudlobby host owner setup --help` ended in an `AssertionError`. It now prints the page that newer versions print. No option changed.
