### Added — a signed-out bot comes back by itself after a new Claude sign-in

A bot whose Claude sign-in was refused kept the old one until somebody restarted it. Once a new sign-in is saved, the
next check restarts it, only while it is idle with nothing in the background, and asks it to pick up the message Claude
refused. Any other restart that resumes the conversation asks it the same. Each saved sign-in is tried once. A bot whose sign-in still works is not touched.

### Fixed — `bot restart` and updates no longer wait 15 minutes for a signed-out bot and give up

They waited for a bare prompt. After a refused sign-in Claude Code shows a hint in the empty box instead, so the bot
never looked idle. For a bot Claude refused, that box now counts as idle when its last turn has ended and nothing runs in
the background.
