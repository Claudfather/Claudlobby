### Added — one `message send` to several bots of one team (#1636)

A bot may give `claudlobby message send` more than one `--to`, up to 10, for bots of one team. Before, a second `--to` ended the command. Every name is checked before the first send, then each bot gets an ordinary message of its own, one after the other, and one that can't take it does not stop the others. `data.recipients` has the request ID, the message ID and the `delivery` of each, `data.counts` how many stand how, and `request show` with the UUID of the command shows the same later. The exit is 0 when every message is received or held.

After 90 seconds no further send begins, and those left read `not_started`. The same command with the same request UUID goes on with those that were never tried. With `--retry-uncertain` it also tries those whose send failed. Nobody gets the message twice.

A send to one bot answers and records as before. A person's send names one recipient, as before.
