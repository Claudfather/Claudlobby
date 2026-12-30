### Fixed — a fresh start waits longer to learn which handoff it should judge (#2924)

A bot that starts with a fresh session looks at the handoff that the session before saved, and types the resume command only when that handoff is young enough. It asks the installed `claudlobby` which file that is, and gave it 5 seconds. Without an answer it judged `.claude/session.md` instead. So on a busy computer a young handoff could stay unread, or the command could be typed for one that is too old, and nothing in the start's log said why. The start now waits 30 seconds for that answer, and goes on as soon as it comes. If none comes, it still judges `.claude/session.md`, and `startup.log` says so, with the reason when there is one. `bot handoff` asks as before.

The event `resume_skipped` also stays readable when the installation's path, or the resume command, holds a quote or a backslash. Until now such an event was lost or named a wrong path.
