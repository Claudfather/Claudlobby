### Changed — Share pane delivery and session checks in the Python runtime (#3069)

- CLI messages, manager alerts and scripted sends use the same recipient lock, screen reader and chunk writer. Scripted dispatch now prepares the message and checks for a stop in the process that sends it. If the sender dies halfway through a long message, typing stops and the next send refuses the stranded input. A delayed receipt still counts for the original request.
- Startup, watchdog and task rechecks recognize wrapped input, collapsed pastes, menus and faint suggestions. A transcript echo can prevent a duplicate send. Only evidence in the input box can justify another Enter.
- `bot interrupt` sends one Escape. `bot compact` waits for the command to appear before pressing Enter. A graceful stop checks for unsent input, unfinished work and active compaction under the lock.
- Restart and interrupted updates require one live pane across all windows of the private session. A busy pane retains its identity. A hook must come from the pane’s own Claude process tree.
- `bot handoff` can press Enter again when the same command remains visible, without typing it twice. An uncertain request stays available for `--check`. A fresh restart and startup use the same saved handoff, age limit and plugin availability rules.
