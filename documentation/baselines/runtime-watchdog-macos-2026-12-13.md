# Ten minutes of watchdog coverage on an offline Mac canary

Both sessions stayed up for all 1,199 observed bot-seconds. That covers
0.69% of the two bots’ nominal 24-hour window. The run is too short to
estimate a weekly restart rate or compare reliability across releases.

## Workload

The prepared export came from `345ab6b6279920d84eb0906f4b40dd90fcf92f30`,
before the launchd stop and canary terminal changes. The host was an Apple M4
with 16 GiB, macOS 26.1, Python 3.11 and launchd. The offline manager waits
at a prompt. The worker displays a fixed line. Both ran without tasks,
channels or a real provider. Other tests ran on the host during the sample.

On December 13, 2026 a fresh `canary up` started the manager and worker in
sequence. Both public bot starts returned running, in 4.839 and 7.633 seconds
respectively. A subsequent `fleet reconcile` showed both sessions ready.
That is 2 successes in 2 cold starts with no missing outcomes. There were
zero bridge attempts, so the readiness fraction and latency are unknown.

For the next ten minutes, issue `canary tick ID` once a minute, starting
immediately. Sample the idle processes and host load 30 seconds after each
scheduled tick. At ten minutes read `fleet uptime --window 24h` through the
private CLI. Use the [observation procedure](runtime-observations.md) with
the fixture’s own source revision for the saved response. Finish with
`canary down ID` and check that the ID is absent from `canary list`.

## Observations

All ten sweeps completed between 16:21:39 and 16:31:39 UTC. The uptime
read ended at 16:31:39 UTC. Each bot contributed ten samples.

| Bot | Observed seconds | Down seconds | Missing seconds in 24h | Restarts |
| --- | ---: | ---: | ---: | ---: |
| Manager | 600 | 0 | 85,800 | 0 |
| Worker | 599 | 0 | 85,801 | 0 |

The public uptime reader counts an up session with unknown activity as up.
The manager had 600 idle seconds and the worker had 599 seconds of unknown
activity. Overall 171,601 of 172,800 possible bot-seconds were unobserved.
There were zero planned, unplanned, unclassified or after-silence restarts
in 0.001982 observed bot-weeks.

All ten planned idle samples captured the same five PIDs. Each sum counts
the two agents, their two private tmux servers and the recorder once each.

| Measure | Minimum | Median | Maximum |
| --- | ---: | ---: | ---: |
| Summed RSS in KiB | 37,584 | 42,912 | 78,096 |
| Host one-minute load | 3.34 | 3.85 | 5.18 |

Teardown reported removal and the ID disappeared from the public list.
The [Mac cost control](runtime-canary-macos-2026-12-12.md) remains separate.
The Pi workload, Linux process counts and real provider and bridge samples
are still outstanding.
