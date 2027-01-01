### Changed — GitHub App checks (#3070)

The existing Git tests now check that every connection gets a fresh token, the composed configuration contains none, and Git stops before a fallback helper when the App is unconfigured. This retires the duplicate GitHub App scenario in the shell harness.
