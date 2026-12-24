### Changed — Skip macOS CI on documentation-only pull requests

Documentation-only PRs skip macOS CI and keep their Linux checks. The
`macos-on-draft` label requests a macOS run, and pushes to main still run
the full macOS suite.
