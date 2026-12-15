### Changed — one hourly key check, recorded in the Plane, replaces the daily shell check (#3400)

The `creds-check` job now runs `claudlobby _creds-check-tick FLEET` every hour
instead of `creds-check.sh` once a day. It tests every key each bot of the fleet
needs, at the level the bot reads it from (host, root, fleet, bot or channel),
and gives each one of six answers: works, rejected, lacks permission, missing,
no answer or unknown. It tests each key once a run, however many bots use it,
and reads a provider's status page, so an outage reads as "no answer" rather
than a bad key. A check this computer cannot run, such as one that needs
`openssl` or a channel `.env` it cannot read, reads "unknown", never a bad key.
The fleet's Telegram alert chat is one more line: whether the bot that sends
the alerts can see it.

Each answer is recorded in the Plane (`env.key_state`). A key that stops working
opens a key problem: the manager hears once, each bot that needs the key is told
to pause only the work that needs it, and reminders follow the problem's age
(1, 3 and 7 days, then weekly), never the number of runs. A key that
works again, or that no bot uses any more, closes the problem and tells the same
bots. The manager's brief lists open key problems, and each bot's brief lists its
own.

`claudlobby --fleet F host credentials check` runs the same check by hand and
exits 4 when a key has a problem. The job itself fails only when it cannot run.
The old state file `state/creds-check/<fleet>.json` is removed on the first run;
open problems are opened afresh from the first hourly answer.

### Removed — `creds-check.sh` (#3400)

The shell check, its state files and its tests are gone. The Python check
replaces them; see the entry above. `bot.conf` no longer carries
`TELEGRAM_BOT_USERNAME`: only the shell check read it, and the key check reads
the declared username from the fleet file.
