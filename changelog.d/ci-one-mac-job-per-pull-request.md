### Changed — a pull request runs one macOS job

- A ready pull request now runs one macOS job with the tests of what it changes,
  where it ran the whole suite in three. Main's full runs and the nightly still run
  everything on macOS, and so does the `macos-on-draft` label. Marking a draft ready
  no longer repeats its Linux tests.
