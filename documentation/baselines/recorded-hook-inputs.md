# Recorded hook inputs for the runtime cost baseline

On 2026-12-13 (US Eastern), Claude Code 2.1.346 emitted the six
[sample payloads](../../harness/cost_hook_samples.json) during a read-only
Sonnet review. The parent checked a clean worktree with `git status --short`
and read a four-line changelog entry. The capture selected only those two
tool calls, the prompt submission and the first Stop. It discarded subagent
calls and retained the structure of the four background tasks at Stop.

The capture replaced identifiers, paths, free text, model details and
large numbers before writing. The fixtures use stable example IDs, a
neutral permission mode, a short example prompt, reply and file content.
They preserve the tool names, command, argument and response shapes, empty
status output and event types. Replay uses the original benchmark order.
The original prompt lengths, file contents and timing values are unavailable.

Run `.venv/bin/python harness/cost_baseline.py` in a prepared disposable
export with a private HOME and TMPDIR. The runner binds `$BOT_DIR` in the
decoded data to the new canary bot directory and feeds each payload to the
matching installed hooks on stdin. It never executes a recorded tool request.
Setup, payload loading and teardown are outside the measurement.

Require eleven rows with empty `failed_exits`. Compare the
`hook_samples_sha256` on all six hook rows across runs and keep the same
hardware, load conditions and recording policy. The
[earlier macOS control](runtime-canary-macos-2026-12-12.md) used synthetic
payloads. Collect the original runtime with these recordings on an independent
Pi before using them for cutover comparisons. Linux reports attempted
`execve` calls. macOS reports wall time only.
