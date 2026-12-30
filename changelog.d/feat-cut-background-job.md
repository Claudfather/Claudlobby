### Added — a bot hears that a restart ended its background work (#3433)

When a restart or an update stopped a bot whose turn had ended while a command or a monitor still ran in the background,
that work ended and nobody said so. Now the bot gets one line once it is idle again, which names what ended by its kind
and the bot's own description, never by the command. A job without a description of its own is named by its kind. The
bot decides what to do; nothing is run again by itself. When the line can't be sent, the alert `work_resume_failed` says
so.
