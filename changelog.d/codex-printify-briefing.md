### Fixed — Briefings recognize sources available through a skill

Briefings can read Printify orders through the configured skill without an MCP server or separate shell permission for `jq`. The bundled `orders` command now requires `jq` and never falls back to raw orders. Briefings flag failed or incomplete reads and keep results from other sources.
