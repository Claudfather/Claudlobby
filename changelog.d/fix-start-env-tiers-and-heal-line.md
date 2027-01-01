### Fixed — a line without `export` in a `.env` file reaches the bot at every start (#1664)

A bot's session now gets every line that its shell reads from the four `.env` levels, with or without `export`. Before,
such a line was missing when the bot's tmux server was still running from the last session, and at every start when its
value holds `;`, `|`, a backtick or `$(`. The key check takes such lines too.

### Fixed — a bot's start log promises only a heal that keepalive makes (#1613)

The `BRIDGE_MISSING` line said "keepalive owns heal" for every bot. It now says so only where `bridge_heal` is on in the
bot's composed settings, which is where keepalive looks. Otherwise it says that keepalive does not heal this one, and
why. A bot without `bridge_heal` stays dark until it is restarted, also after another session has given the poller back.
