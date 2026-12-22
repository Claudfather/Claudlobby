### Fixed — `bot start` says when the bot has no Telegram token

`bot start` and `bot restart` answered "bot lifecycle effect is unverified; inspect
native state" for a bot without a Telegram token. They now say that the bot has no
token and where to add it. They still fail with exit 6. The start-up log no longer
says that keepalive will heal a missing token: no restart brings one.
