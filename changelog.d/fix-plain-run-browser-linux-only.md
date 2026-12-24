### Changed — a plain run starts a browser on Linux only

On a host that is not Linux, `heavy-slot.py run -- COMMAND` now refuses a Chromium-family browser at exit 80 with nothing started, naming the browser and the host, as `run --profile render` is refused there; a version read is refused the same way. On Linux, a browser a plain run runs is kept to its page as before.

### Changed — a render's proxy keeps a bounded list of upstream open times

A render's proxy counts every upstream it opens and keeps the largest open time, and it keeps the first 4,096 open times for the 95th percentile in its report (`hop`: `connects`, `connect_ms_p95`, `connect_ms_max`), on every host.
