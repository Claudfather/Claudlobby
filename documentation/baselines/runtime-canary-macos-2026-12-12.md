# Runtime canary control on macOS, 2026-12-12

This records one functional control for [#3070](https://github.com/Claudfather/Claudlobby/issues/3070).
The reference workload still needs Pi samples. There is no acceptance threshold
in this run.

## Workload

Prepared disposable export on Apple M4, 16 GiB, macOS 26.1, Python 3.11,
tmux 3.6a and launchd. The runtime comes from `63511e009f2778d94caadf9b792c2de982c4e757`
with the canary from [#3351](https://github.com/Claudfather/Claudlobby/pull/3351).
The runtime scripts tree is `01ceaa6476560abc855572372486d2ed5091a626`.
The measurement script blob is `1ae760ca3916a0b282c697d6bbe9f21564588221`.

Run `.venv/bin/python harness/cost_baseline.py` from a prepared export with a
private HOME and TMPDIR. It allocates a new two-bot canary with its own recorder,
measures the paths below and tears it down. Save stdout as JSON Lines and check
the exit status. Linux requires strace. The counter includes failed execve
attempts in the measured process trees. The wall time includes tracing on Linux.
Do not compare a traced Linux measurement directly with a Mac measurement.

The manager displays an idle prompt and the worker a fixed line. No real
provider, bridge, timer schedule or external destination is configured.
The hook sets use the generated settings and fixed synthetic Bash and Read
payloads. They still need comparison with approved recorded inputs. Wall time
for a hook set sums its sequential invocations. Incidental emission is disabled
in the measured children. The message operation still writes its required
durable records and runs the real recipient submit hooks in the agent process.
The recipient is outside the sender's traced process tree. A separate untimed
message establishes receipt history before the measured send. The no-op uses
the scheduled task recheck entry with its existing off switch.

## Wall time

One complete pass on December 12 from 18:11:41 to 18:11:49 UTC. One-minute
load ranged from 7.04 to 7.27. Each row has one successful sample. Each execve
count is unavailable on this platform. Counts of commands below describe the
workload only.

| Path | Commands | Wall ms |
| --- | ---: | ---: |
| Idle manager watchdog | 1 | 575.632 |
| PreToolUse Bash | 5 | 804.250 |
| PreToolUse Read | 2 | 125.504 |
| PostToolUse Bash | 1 | 54.085 |
| PostToolUse Read | 1 | 89.788 |
| UserPromptSubmit | 3 | 27.002 |
| Stop | 3 | 477.790 |
| Fleet pulse | 1 | 1908.795 |
| Fleet reconcile | 1 | 789.285 |
| Message send with verified receipt | 1 | 1310.567 |
| Disabled task recheck tick | 1 | 96.888 |

Two earlier instrument trials failed the message check. An input buffer kept
the startup prompt and corrupted receipt integrity. After separating submissions
the first send could still return before the first receipt arrived. A read of
that same ID showed delivered. The instrument now requires a verified control
receipt before timing a distinct send. It never retries an uncertain send.

## Observation gaps

A separate idle run on the same machine from 18:05:26 to 18:06:01 UTC sampled
three times over 35 seconds. Both bots were ready on all three reads (6/6).
The same two agents, two tmux servers and recorder were present at every sample.
Their summed RSS was 40,320, 38,848 and 38,816 KiB, counting each PID once.
One-minute load was 13.34, 12.04 and 12.44. The two cold bot starts succeeded
(2/2) in 5.300 and 7.708 seconds from CLI invocation. There was no periodic
watchdog. Fleet uptime reported zero observed seconds for both bots. The
denominator is zero observed bot-weeks, so uptime and unplanned restart rate
are unknown. With zero bridge attempts there is no fraction or latency sample.

A separate `python -X importtime -m claudlobby _task-recheck-tick --help` on
this Mac reported 14.046 ms cumulative for the parser import, including
13.586 ms for commands and 13.038 ms for command_result. These nested values
are not additive and exclude dispatch. The Pi import budget remains open.
