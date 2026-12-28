### Added — each start of the computer goes on record, and `claudlobby host boots` lists them (#1644, #995)

The hourly host health check records each start of the computer once, with how the start before it ended: whether an orderly shutdown had begun, and when that start last wrote. `claudlobby host boots` lists them, the newest first, and `--json` has the same. It records only: nothing is sent and nothing on the computer changes. Reading the system journal takes the right to do so; without it the end of a start reads "not known". The Mac part is tested on saved outputs only.
