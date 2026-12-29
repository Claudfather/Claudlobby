# library/connectors/

One folder for each outside service a bot can use:

| File | What it holds |
|---|---|
| `connector.yaml` | Every fact about the service, once: its MCP server if it has one, its keys, its tools |
| `guide.md` | What the bot reads under `## Integrations`, with no header. Sign-in, the few calls it makes, the traps, what a failure looks like, when to use something else |
| anything else | A file only this service uses, such as `vercel/vercel_preview_gate.sh` |

A bot gets a service through `connectors:` in `fleet.yaml`: `connectors: [notion, vercel]`. It brings what the folder has: the server, the guide and their keys. `notion: {server: false}` leaves the server out, and brings the guide and the keys the guide needs. [More on the list](../../documentation/fleet-yaml-schema.md#botsnameconnectors).

## connector.yaml

```yaml
title: Gadget
keys:                       # what the guide's commands need, and the server too
  GADGET_API_KEY:
    description: Gadget API key
    level: fleet
    secret: true
    docs: [https://gadget.example.com/docs/errors]
    read: 2026-12-19
    check:
      kind: http
      request: GET https://api.gadget.example.com/v1/me
      send: {Authorization: "Bearer ${GADGET_API_KEY}"}
      needs: read the account's gadgets
server:
  command: npx
  args: [-y, 'gadget-mcp@1.2.3']
  env: {GADGET_TOKEN: "${GADGET_API_KEY}"}
  as_of: 2026-12-19
  tools:
    read_only: [list_gadgets, get_gadget]
    ask: [delete_gadget]
```

`title` is the only required field. A field that isn't named on this page, a name written twice in one table, or a value of the wrong kind is refused with the file's name.

**`keys`**: each `${NAME}` the service reads. Put a key that only the server needs under `server.keys`, so a bot with only the guide isn't asked for it.

- `description`: what the value is, for the person who fills it in. `tests/test_connectors.py` fails without one.
- `secret`, required: can the service sign in without this value? No: `true`, a user name and a key file's path included. Yes: `false`, as for a host, a project or a shop.
- `level`: `host`, `root`, `fleet` or `bot`, where the value conventionally belongs. A value at any level is found, and the most specific one wins. `root` is being wound down.
- `address`: whether a `secret: false` value says where the service's keys are sent. `connector keys set` and `remove` name such an address before the yes, with the bots whose saved key goes there. Leave it out for a value that stands in the server's `url`, in one of its `args` that is an address, or in a `request`, `token`, `only` or `instead` of a check: that is read there. Of any other `secret: false` value they say "if it is an address" until this says `true` or `false`. `tests/test_connectors.py` fails for a shipped one that neither tells.
- `source`: only where the install can supply the value itself (`known_values.KNOWN_CREDENTIAL_SOURCES`). Leave it out when a person supplies it.
- `scope: instance`, under `server.keys`: one key for each instance of the server. Notion's `TOKEN` is `NOTION_TOKEN`, and `NOTION_WORK_TOKEN` for an instance `work`.
- The rest says how the key is tested: see [Testing a key](#testing-a-key).

A key that isn't declared here is never written into a new `.env`, checked or reported as missing.

**`server`**: `command`, `args` and `env`, or `type`, `url` and `headers`, as `.mcp.json` takes them.

- Write a path inside the fleet from `${FLEET_ROOT}`, `${BOT_DIR}` or `${CLAUDLOBBY_ROOT}`. Any other absolute path stops composing, unless the bot lists it in `external_paths`.
- `as_of`: the day the exact pin was last checked. The server and everything it depends on are installed as of the end of that day (UTC), so every computer gets the same. Every npx or uvx server has an exact pin and this date. Move the two together, and give services with the same pin the same date.
- `tools`: the server's tools, by what a bot may do with them. `read_only` run without asking and `ask` wait for a person. `all` is for a server whose every tool may run without asking, and stands alone. A tool in no list waits for a person, which stops a bot that runs unattended. A bot that needs one more gets it in `tool_permissions.allow`.
- `wrapper`: a script in `claudlobby/_runtime_scripts/` that the server starts inside, as `github-app` does.
- `deprecated`: what to use instead. A bot that lists the server keeps it and its tools, with a warning. The guide no longer brings them.

**`tool_grants`, `ask_grants`, `deny_grants`**: permission rules that aren't the server's own tools, such as those of the Claude account's Gmail connection. `tool_grants` can't stand beside a server's `read_only`. [How each works](../skills/README.md#grant-contract-tool_grants). A rule matches a command's text, so it isn't the only gate a change needs.

**`requires`**: `skills` and `protocols` that a bot with this service gets as if it had listed them.

## Testing a key

The hourly key check asks the provider whether each key still does what the bot needs. Every `secret: true` key has a `check`, is read by another key's, or says under `not_checked` why nothing can test it. `tests/test_key_checks_services.py` fails without one.

Take the request from the provider's own pages, and put them in `docs` with the day you read them in `read`. Choose the cheapest request that only reads and that needs what the bot does with the key: never one that writes, sends a message or spends money. What the pages don't settle stays `unknown`. `either` names a key that can stand in this one's place.

| `check` field | Meaning |
|---|---|
| `kind` | `http`, `graphql`, `github`, or one whose key signs here and is never sent: `google` (a service account's file, exchanged at `token` for `scope`) and `snowflake` |
| `request` | `METHOD URL`. `${NAME}` is another value the check reads, `${NAME:-default}` one it can do without. A table of region to request asks each until one accepts the key |
| `send`, `form`, `json`, `query` | Headers, the body of a POST, a GraphQL query. The key goes in a header, and in a form only where the provider takes it nowhere else |
| `login` | `github` only: `token` or `app` |
| `reads` | Other values the check needs that no request names |
| `instead` | `{NAME: "METHOD URL"}`: the only request made where `NAME` is set, for a provider on the fleet's own computer |
| `only`, `shape` | `{NAME: [values]}`, `{NAME: pattern}`: with any other value the key isn't sent, and reads `unknown`. `connector keys set` asks again for a value that `shape` doesn't take |
| `error`, `codes` | Where the answer holds the provider's error (a dotted path), and `{result: [code, ...]}` with `*` and `?`. Read before the HTTP status |
| `rejected`, `lacks_permission` | HTTP statuses. `[401]` and `[403]` unless given, `[]` where the status doesn't say |
| `wrong_value` | `{status: NAME}`: the key works, and `NAME` is at fault |
| `status_page` | `{url, component}`: during an open incident there, a refusal is no answer |
| `reaches`, `empty` | `{what: path}`: the list of what the key reaches, and what an empty one means if not `lacks_permission` |
| `choices`, `settles` | The fields of that list to offer, and the other values that choosing an item gives |
| `clock` | Seconds this computer's clock may be off before a refused signature reads `unknown` |
| `refused`, `means`, `needs` | Words for the person: what a refusal can mean, what `works` means, what the bot does with the key |

## How a local server starts

A server with a `command` starts through `connector-launch.py`, which the composer writes in front of it. A server with a `url` is written as it is.

1. A shipped server with an empty `secret: true` key doesn't start: Claude Code shows it as failed, and `connector_not_started` is recorded. Set the key and restart the bot. Any other empty key is recorded as `connector_key_empty`.
2. An npx or uvx server runs from its installed copy, one for each pin and date, under `state/mcp/`. Without a copy it starts through npx or uvx as of the same day, which leaves an extra process running beside it, and that is recorded.
3. The launcher replaces itself with the server.

`claudlobby host update apply` and a first start install the copies that they need, a daily job does it again, and `claudlobby --fleet <fleet> host cache warm` does it now. `claudlobby config apply` installs none, so when you add a service, run `host cache warm` before it. `host doctor`'s `mcp-launch` line names each server without a copy, and why. `not installed` and `its Python is gone`: run that command. `not an exact version pin`: pin it. `the copy has no '<command>' command`: correct the server's `args`. The other reasons have no fix, and the server keeps starting through npx. [The launcher's options](../../documentation/runtime-script-reference.md)

## A fleet's own service

A fleet's `library/connectors/` isn't read yet, and `config validate` warns of one. Its own services are two files in its library, each used in place of that half of the folder here:

- `mcp/<name>.json`: the entry for `.mcp.json` under the service's name, beside `_env_contract` (the keys, with `default_tier` for `level`, and `address` as above), `_permissions_contract` (`tools`, and `read_only_tools` for those that run without asking), `_resolve_as_of`, `_wrapper`, `_deprecated`, and `_global_binary`, an installed command to use in place of npx when there is no date.
- `integrations/<name>.md`: the guide, under a header with `title`, `env_contract`, `tool_grants`, `ask_grants`, `deny_grants` and `requires`. Here `tool_grants` names the server's tools too, the same ones as `read_only_tools`.

A key of `provided_by: composer` is one that `fleet.yaml` gives, so nobody is asked for it. Keys that only a fleet's file declares read "Not checked": a fleet's file can't say where a key is sent.
