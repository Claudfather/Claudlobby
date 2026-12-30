### Changed — each service the library ships is one folder (#3402)

A service such as Slack or Notion is now one folder, `library/connectors/<name>/`: `connector.yaml` holds its MCP server, its keys with the request that tests each one, and what each tool may do; `guide.md` is the text a bot reads; a script that only that service uses lies beside them. `library/mcp/`, `library/integrations/` and `claudlobby/key_checks.yaml` are gone. A key is written once, and a field name that the format doesn't have, a name written twice in one table, or a value of the wrong kind is refused with the file and the field, whether or not a bot uses the service. [`library/connectors/README.md`](../library/connectors/README.md) describes the format.

- `fleet.yaml` stays as it is: `mcp: [slack]` is still the server with its guide, and `integrations: [slack]` the guide and its keys.
- A fleet's own files in its `library/mcp/` and `library/integrations/` work as before, and each replaces its half of a service with the same name. A fleet's own `library/connectors/` isn't read yet, and `config validate` warns of one (`connectors-unread`).
- `config validate` warns once of a missing key that a service's server and its guide both use, where it warned twice.
- `config validate` and `host doctor` name a shipped file as `slack/connector.yaml`, where they named `slack.json`.
- The script that keeps Vercel from building previews is now `library/connectors/vercel/vercel_preview_gate.sh`. A repository that already has its copy needs nothing.

**What to do:** only for a fleet with its own copy of the Vercel guide (`local/<fleet>/library/integrations/vercel.md`): change `integrations/vercel_preview_gate.sh` in it to `connectors/vercel/vercel_preview_gate.sh`.
