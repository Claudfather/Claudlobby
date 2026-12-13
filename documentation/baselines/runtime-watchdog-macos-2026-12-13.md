# Ten minutes of watchdog coverage on an offline Mac canary

This [#3070 control](https://github.com/Claudfather/Claudlobby/issues/3070)
recorded 100% uptime over 1,199 observed bot-seconds. That covers just
0.69% of the two bots’ nominal 24-hour window. The run is too short to
estimate a weekly restart rate or compare reliability across releases.

## Workload

The prepared export came from `345ab6b6279920d84eb0906f4b40dd90fcf92f30`,
before the launchd stop and canary terminal changes. The host was an Apple M4
with 16 GiB, macOS 26.1, Python 3.11 and launchd. The offline manager waits
at a prompt. The worker displays a fixed line. Both ran without tasks,
channels or a real provider. Other tests ran on the host during the sample.

On December 13, 2026 a fresh `canary up` started the manager and worker in
sequence. Both cold starts succeeded (2/2, no missing outcomes), in 4.839
and 7.633 seconds from public bot start to running. A subsequent
`fleet reconcile` showed both sessions ready. With zero bridge attempts,
the bridge readiness fraction and latency are unknown.

## Observations

From 16:21:39 to 16:31:39 UTC we ran `canary tick ID` once a minute and
sampled idle processes and load 30 seconds after each scheduled tick.
All ten sweeps completed. The [observation procedure](runtime-observations.md)
used the private CLI’s final `fleet uptime --window 24h` response.
Each bot contributed ten samples.

| Bot | Observed seconds | Down seconds | Missing seconds in 24h | Restarts |
| --- | ---: | ---: | ---: | ---: |
| Manager | 600 | 0 | 85,800 | 0 |
| Worker | 599 | 0 | 85,801 | 0 |

The public uptime reader counts an up session with unknown activity as up.
The manager read idle and the worker’s activity was unknown throughout. Overall 171,601 of 172,800 possible bot-seconds were unobserved.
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
