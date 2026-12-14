# Recorded hook inputs for the runtime cost baseline

Claude Code 2.1.346 emitted the [samples](../../harness/cost_hook_samples.json)
during a read-only Sonnet review on December 13, 2026 (US Eastern). Capture
kept the parent prompt, Bash and Read events and first Stop. Identifiers,
paths, free text, model details, permission mode and large numbers use
stand-ins. Replay preserves the benchmark order and rebinds `$BOT_DIR` in
the payloads. Only installed hooks run, never the recorded tool requests.

Run `.venv/bin/python harness/cost_baseline.py` in a prepared disposable
export with private HOME and TMPDIR. Require eleven rows with empty
`failed_exits` and matching `hook_samples_sha256` across all six hook rows
and both runs. Match hardware and load. The [earlier macOS control](runtime-canary-macos-2026-12-12.md)
used synthetic payloads and measured wall time only. Collect the original
runtime on an independent Pi with these recordings and attempted execve
counts before comparing any replacement.
