### Fixed — bots can be stopped and started after the data folder was copied or restored

`bot stop`, `bot start` and `bot restart` were refused when a copy or a restore had changed the permissions of
`state/bot-lifecycle.lock`, and a stop would be for `state/stop-requests` too. Claudlobby now puts such permissions right
and goes on. When it can't be sure that only this account changed them, it still refuses, and says what to run.
