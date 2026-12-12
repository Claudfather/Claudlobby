# Comparing runtime reliability

Use the same independent installation profile, hardware, roster, provider,
channel configuration and traffic on both sides of a cutover. Keep separate
records for each platform, workload and revision. An offline agent cannot
establish provider or bridge readiness. Do not use credentials, message
bodies or operator paths in the notes. Keep raw receipts private.

## Capture one window

1. Choose a fixed roster and a 24h, 7d or 30d window. Record the planned
   idle sample times, cold launches and bridge attempts before starting.
   Retain their individual timestamps, results and reasons for gaps.
2. In the independent installation save the unedited JSON output of
   `claudlobby --root ROOT --fleet FLEET --json fleet uptime --window 24h`
   as `uptime.json`. Record the UTC time of that read. A window that spans
   a roster, configuration or revision change cannot isolate that change.
3. Make a private observations file. This example uses placeholders.

```json
{
  "hardware": "control board, 8 GiB",
  "workload": "two offline agents, one-minute watchdog, no channels",
  "fleet": "example",
  "source_revision": "replace with data.source_revision",
  "end_utc": "2026-01-08T00:00:00Z",
  "window": "24h",
  "bots": {"manager": [], "worker": ["unplanned", null]},
  "cold": [3.4, "timeout"],
  "bridge": [],
  "idle": [{"rss_kib": 45678, "load1": 0.6}, null]
}
```

For each bot classify each `restart_count` episode from the incident
and operator record as `planned`, `unplanned` or `null` for unknown. Repeated
kicks during one outage count once. The uptime reader separates episodes
after a long silence. The report preserves those counts outside the rate.
The report withholds the fleet rate when any counted episode is unclassified
or a bot has an unplanned restart and zero observed seconds. In both cases
the report retains the episode counts.

For each cold launch and bridge attempt, record seconds from invocation
to confirmed readiness, `"timeout"`, `"failed"` or `null` for a missing
outcome. Exclude warm launches. The confirmed fraction divides observed
successes by all attempts including missing outcomes. Report the missing
count alongside it. Use an empty list for zero attempts. A fraction with
no denominator is unknown.

For each planned idle observation, count each bot, session server and recorder
PID once in the summed resident KiB, and record concurrent one-minute host
load. Use `null` for a missed or incomplete sample. Keep the roster of
process roles, cadence and observation duration with the raw results.

## Generate the report

From a prepared disposable export with private HOME and TMPDIR run
`.venv/bin/python harness/reliability_baseline.py observations.json < uptime.json`.
The instrument reads saved observations only. It reports the nominal window
ending at the supplied read time. The uptime response does not timestamp
that boundary or prove the operator's classifications. Check the retained
receipts before comparing runs.

The report weights uptime by observed bot-seconds using the rounded seconds
from the public read. Missing time is the difference between the fixed roster's
possible and observed seconds. One observed bot-week is 604,800 observed
bot-seconds. With no exposure, both uptime and unplanned restarts per observed
bot-week are unknown. A short observation cannot establish long-run reliability.
