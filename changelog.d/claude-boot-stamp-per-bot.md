### Fixed — `host doctor --switches` names the bots that record their start prompts (#4153)

`boot-capture-stamp` can be set in a bot's own `env:` or in a `.env` file, and a `.env` file wins. The table looked only
at the shared `.env` files, so it showed "off" while a bot had it on in its own `env:`. It now works the answer out for
each bot, as a start does, and names the bots that have it, in the table and in `--json` (`bots`). Where a `.env` file
decides, it says so. When the `.env` files cannot be looked up, the row says "unknown".
