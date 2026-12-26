### Fixed — a bot whose turn waits on a command it started is no longer reported as hung after half an hour (#3229)

A bot can wait inside a turn for a command it runs in the background: a CI watch, a wait for a reply. It makes no tool call meanwhile, so after half an hour fleet-pulse told its manager "likely hung mid-task", and for a manager the alert chat too.

Before it raises `activity_stuck`, the pulse now looks whether such a command still runs under the bot's session. If one does, it records the wait once, as `activity_waiting`, and alerts nobody. After an hour without a tool call the alert comes all the same, because a command can hang too. Its text then names the command's program, and so does `waits_on` in the event. A longer `activity_stuck_threshold` of the bot's own still counts, and one under ten minutes still alerts first. When the command ends, the usual half hour starts again.

Nothing changes for a turn that waits on no command, for a bot with no turn open, and where the processes cannot be read. There is no new setting.

**A real hang beside a command that never ends**, such as a server the bot keeps running, is now reported after an hour instead of half an hour.
