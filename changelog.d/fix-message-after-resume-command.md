### Fixed — a message sent while a bot starts no longer arrives before its resume command

A bot that starts with a new session first gets its resume command, which restores its
saved context. The start types that command once Telegram is up, seconds after the
session exists. A message sent in those seconds was typed first, and the bot worked on it
without its context. The message now waits until the start has typed its own input, for at
most 60 seconds. If the start takes longer, the send fails as it does for a bot that is not
running, and the message can be sent again. Alerts and scheduled prompts that are typed
straight into a bot's pane do not wait.
