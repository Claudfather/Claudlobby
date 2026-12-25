### Fixed — Claude can lock its own files again once a bot has started

Before a bot's first prompt, a start enters a few answers in Claude's own files: the bot's folder as trusted in `.claude.json`, the permission prompts in `settings.json`. It locked them with a plain file named `.claude.json.lock` or `settings.json.lock` and left that file there. Claude's own lock is a folder of the same name, so from then on Claude could not make it and saved without a lock. Two Claudes that save at the same time can then lose each other's entries. With that file there, one bot's folder was missing from the list of trusted folders, and the bot waited at "Trust this folder?" until its start gave up.

- **A start now takes Claude's own lock** while it writes, the way Claude does, and gives it back. It changes only its own keys.
- **It removes the file that an earlier version left**, the first time a bot starts: only a plain, empty file of the same user at that exact path, and only when nobody holds it. Anything else there stays, and the bot's `logs/startup.log` names it.
- **It looks again right before Claude starts**, and enters what has gone missing since the start began.
- **When it cannot get the lock within 30 seconds**, it leaves that file alone, says so in `logs/startup.log`, and the start goes on.
- **A linked `settings.json` stays a link.** A start used to put a plain file in its place. When the folder it leads to can't be written, nothing is entered there now, and `logs/startup.log` says so.
- **A `settings.json` that holds no JSON object is still replaced, but no longer lost:** a copy stays beside it as `settings.json.unreadable-…`, and `logs/startup.log` names it.
- **The bot's folder is entered under its name on disk, with the links in its path resolved**, the way Claude looks for it. Behind a link, Claude used to ask until somebody had answered once.
