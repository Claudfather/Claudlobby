### Fixed — keepalive's compaction: a false alert, and requests lost to reports (#1053)

keepalive types `/compact` for a bot's own request and then looks for the compaction's row in the bot's transcript. When the compaction ended within seconds, the look missed that row. Ten minutes later the critical alert `compaction_not_proven` went out although the compaction had run. The look reads the transcript from its end, and it stopped at the first row older than the `/compact`. What Claude Code writes back after a compaction can carry older times, so the look stopped before it reached the compaction's row. It now stops only at an older call to the model.

A manager's waiting request was cancelled by a worker's report on an assignment, because any message that names an assignment counted as a new assignment for the bot. Now only a real delivery ends the request.

Limit: the look still reads at most the last 2 MiB of the transcript.
