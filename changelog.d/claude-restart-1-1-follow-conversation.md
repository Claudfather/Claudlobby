### Fixed — a restart continues the conversation the pane last showed (#2697)

The native-session receipt now follows an in-pane `/resume` and a forked session as it already followed `/clear`: a SessionStart that changes the session ID inside the recorded process replaces the receipt's ID, so the next plain restart reopens the conversation that was on screen, not the one before it. A compaction or a startup that names another ID is still refused, and every other check stays: the same process, a directory inside the bot's own, and a transcript under the bot's own account and folder.

### Added — a refused session capture is recorded on the plane (#2697)

When the SessionStart hook's `_native-session capture` refuses, it records a `native_capture_refused` event (notice) carrying the reason and the bot's unit label, anchored on the bot, or on the host when the bot's configuration could not be read. Before, the refusal showed only as a hook error on the bot's pane. A refusal the plane cannot take says so on the pane.
