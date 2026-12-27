### Changed — `connector keys set` and `remove` say where saved keys will go (#3401)

Some values say where a key is sent, such as Home Assistant's `HA_URL`. When `claudlobby --fleet FLEET connector keys set`
changes one, or `remove` uncovers another one, the summary before the question shows the new address in full and names each
saved key that goes there, with its bots. That includes a bot that keeps a key of its own when you give a new address and
a new key together. A saved key is tested at a new address after your `yes`, right after the save and before the restarts
are offered.

`set` asks again for a value that its provider's test would not take, such as a Snowflake account name with a space.

In a connector's `connector.yaml`, and in the `_env_contract` or `env_contract` of a fleet's own, `address: true` or
`address: false` says whether a value that is no key is such an address, where the file does not show it already.
