### Fixed — a keepalive tick opens plain files only

`keepalive.sh` opens small files in a bot's own folder by name. It now looks at them at the start of a tick. Where one is there and is neither a plain file nor a folder, the tick ends before it does anything and says which, on stderr and in `state/logs/keepalive-all.log`; the sweep goes on with the next bot, and the `keepalive_failed` alert names the bot, as today. Take the file away, and the next tick runs.
