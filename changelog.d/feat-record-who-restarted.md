### Added — a restart records who asked for it, and whether the session is new (#1583)

Every start already said on record why it happened: a person's command, the weekly restart, keepalive, an update. Nobody could read there who had asked. Now each restart through `bot restart` leaves a row of its own, `bot_restarted`:

- `by`: `operator`, or the bot that asked. The command finds this out itself; nobody can type it in.
- `fresh`: whether the bot got a new session or carries on with its own.
- `ready`: `false` when the command could not prove that the bot came up again.
- `cause`: the word that the start itself records.

`claudlobby event list --bot <bot>` shows all four, and `--type bot_restarted` shows only these rows. They also come from `fleet restart`, from the rolling and the weekly restart, from a connector change that restarts a bot, and from a bot that restarts itself. When the row can't be written, the restart goes on, and the answer says so.

A restart by keepalive, by a host update or by the service manager has no such row: the row of its start names the cause, as before.
