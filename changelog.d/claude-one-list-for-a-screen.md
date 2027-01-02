### Added — a screen can read one team's connectors and keys as they are now

- A new read, `connectors?fleet=TEAM`, gives a screen the list that `claudlobby connector keys list` shows at a terminal: each service the team's bots have, with its keys, where each value comes from, whether it is set, what its last test said, and which bots use it.
- A key that a person saved by hand is in the list at once. Until now a screen saw only what the hourly check had recorded.
- Each bot on a key says whether it runs with the saved value, and whether a restart would give it that value.
- While a problem is open for a key, the list says since when, why, and what puts it right, with the same `id` and the same `help` as the `keys` read. So a problem shown elsewhere and the key here are the same one.
- `github` says how the team's own GitHub App stands: not linked, made and waiting for its repositories, linked and unused, or in use by named bots. It is worked out from what is saved on the computer. GitHub is not asked.
- `could_add` lists the services of the catalog that the team doesn't have, each with the keys it would need. `other_keys` lists the keys that belong to no service, such as a bot's Telegram token.
- A service that a file of the team's own describes is marked, since such a file wins over the catalog's.
- The list never has a value or a part of one, a path, or the words of a check. What could not be read is named in `cannot_tell`. When the whole list can't be made, the read says that it can't tell, and never answers with an empty list.
- The service that the website talks to opens no key file for this. For each read it starts its own installation's command, which ends with its answer, and waits at most 12 seconds for it.
- A session over the website's page can read it, for the computer's own teams only, as it can read `keys`.
- `keys` is unchanged. Its contract now says that it is the part of `connectors` that the hourly check recorded.
