### Added — merging or closing a pull request stops its test run

A pull request's `tests` run no longer goes on, or waits for a runner, after the
pull request is merged or closed. Main's own run is not touched.
