### Changed — one module reads a service's server and guide files (#3402)

`claudlobby/connectors.py` finds and reads `library/mcp/<name>.json` and `library/integrations/<name>.md`, and the other parts of the package ask it. What a bot is given stays the same. When a fleet uses a server file that holds a list, or a file with a key or permission section that isn't a table, `config validate` and composing end with an error that names the file. The bots that don't use that file are still composed, as they are beside one that isn't JSON.
