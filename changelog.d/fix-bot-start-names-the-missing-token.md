### Fixed — `bot start` says when the bot has no Telegram token

`bot start` and `bot restart` answered "bot lifecycle effect is unverified; inspect
native state" for a bot without a Telegram token. They now say that the bot has no
token and which file to put it in. They still fail with exit 6. The start-up log no
longer says that keepalive will heal a missing token: no restart brings one. A token
that is only in the bot's channel folder, where the Telegram plugin finds it, is not
called missing. When a file the token may be in cannot be read, or holds a line only a
shell can read, the general message stays.
