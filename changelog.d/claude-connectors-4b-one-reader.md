### Changed — one module reads a service's server and guide files (#3402)

`claudlobby/connectors.py` finds and reads `library/mcp/<name>.json` and `library/integrations/<name>.md`, and every other part of the package asks it. What a bot is given stays the same. An error about one of these files now always names the file: a server file that holds a list, or a key section that isn't a table, used to end `config validate` or a compose with a bare Python error.
