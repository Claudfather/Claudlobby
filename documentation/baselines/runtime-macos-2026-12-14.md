# An hour on the original macOS runtime, December 14, 2026

The uptime reader credited the [Phase 0 canary](https://github.com/Claudfather/Claudlobby/issues/3070)
with 7,198 observed bot-seconds of uptime. That covers 4.17% of the
nominal 24 hours for two bots. This extends the [ten-minute check](runtime-watchdog-macos-2026-12-13.md)
with a separate run. It cannot establish a full day of uptime or a change
in weekly restart rates.

## Workload on December 14, 2026 (UTC)

Both runs below used prepared exports with private HOME and TMPDIR on
an Apple M4 with 16 GiB, macOS 26.1, Python 3.11 and launchd. Each had
its own units, tmux servers and Plane. The offline manager waited at a
prompt and the worker displayed a fixed line. Neither had a real provider
or channels. Host load varied with other work, including local reviews
and short test exports.

The hour used `b8fe0db680076f4d14e4311eb8ea76caeb81e07c`.
Both cold launches succeeded (2/2, zero missing), in 4.614 seconds for
the manager and 7.351 for the worker from public start to running.
`fleet reconcile` confirmed both sessions ready. There were zero bridge
attempts, so readiness fraction and latency are unknown.

## Watchdog observations

From 03:04:39 to 04:04:39 UTC the driver invoked `canary tick ID` once
per minute. All 60 one-shot sweeps completed. The recurring timer was
not exercised. Brief outages between heartbeat samples could go
undetected. There were no tasks or messages. The final
`fleet uptime --window 24h` read and the [reliability report](runtime-observations.md)
gave the following coverage.

| Bot | Samples | Observed seconds | Down seconds | Missing seconds |
| --- | ---: | ---: | ---: | ---: |
| Manager | 60 | 3,599 | 0 | 82,801 |
| Worker | 60 | 3,599 | 0 | 82,801 |

The manager read idle throughout. The worker's activity was unknown,
which the reader counts as up while the session is present. Altogether
165,602 of 172,800 bot-seconds were unobserved. There were zero unplanned
restarts in 0.011901 observed bot-weeks (0 per observed bot-week) and no
planned, unclassified or after-silence restarts.

All 60 idle samples, taken 30 seconds after each scheduled sweep start,
captured the same five processes. Summed resident memory counts each
agent, each private tmux server and the recorder once.

| Measure | Minimum | Median | Maximum |
| --- | ---: | ---: | ---: |
| Summed RSS in KiB | 37,360 | 47,392 | 94,816 |
| Host one-minute load | 1.53 | 2.69 | 9.34 |

`canary down ID` confirmed removal and the ID disappeared from `canary list`.

## Recorded hook replay

A separate canary ran the [recorded input benchmark](https://github.com/Claudfather/Claudlobby/pull/3412)
at `25a9cf0d6a3251e53ae97248e8ff5ec0fe418619`. Both revisions used the
same runtime scripts tree, `750d53e1def826bde1e199dfd4ef1dc921012bab`.
Run `.venv/bin/python harness/cost_baseline.py` in the prepared export.
The six hook rows all used the redacted sample file with SHA-256
`94590bed076f9ceb00249ec7c4d362b0d5add03d055b0ec8a9ad57914f86e87d`.

The 11 timed paths ran earlier, from 02:41:05 to 02:41:13 UTC. One-minute load
was 3.40 to 3.53. Each path had one successful wall-time observation
and no missing wall samples. All 11 execve attempt counts are unavailable
on macOS. Linux counts failed attempts too and excludes the separately
supervised recipient. Commands count top-level invocations. Hook times
sum their wall durations. Timed commands ran with incidental Plane emission
disabled (`PLANE_EMIT_DISABLED=1`). The message send followed an untimed
control and still required durable recording and a verified receiver receipt.

| Path | Commands | Wall ms |
| --- | ---: | ---: |
| keepalive | 1 | 326.117 |
| PreToolUse.Bash | 5 | 696.542 |
| PreToolUse.Read | 2 | 58.346 |
| PostToolUse.Bash | 1 | 47.393 |
| PostToolUse.Read | 1 | 47.426 |
| UserPromptSubmit | 3 | 15.65 |
| Stop | 3 | 1848.212 |
| fleet.pulse | 1 | 1582.45 |
| fleet.reconcile | 1 | 637.258 |
| message.send | 1 | 1282.991 |
| noop | 1 | 101.858 |

An earlier pilot used a noncanonical session identifier. These figures
use the corrected input. The [December 12 run](runtime-canary-macos-2026-12-12.md)
used synthetic hook inputs. Neither run establishes a speed change.
Pi import timing, traced execve attempt counts and matched Pi costs remain open.
