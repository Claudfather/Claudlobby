# library/mcp/

MCP server wire-config fragments — small JSON files containing one MCP server definition each, plus compositor-only metadata. The compositor merges selected fragments into a single `.mcp.json` per bot, and separately derives env-var requirements and tool permissions from that same metadata.

## What belongs here

One `.json` file per MCP server. Use `${ENV_VAR}` placeholders for secrets — never hardcode tokens. Fragments are flat, not wrapped in `mcpServers`: the compositor takes whichever top-level key doesn't start with `_` as the server config.

For an in-fleet absolute **path** in a fragment (a local server's `dist/index.js`, a socket), write it against a composer anchor — `${FLEET_ROOT}/…`, `${BOT_DIR}/…`, or `${CLAUDLOBBY_ROOT}/…` — never a raw absolute. The deny-by-default source guard fails `generate` on any un-anchored, un-declared absolute path in a fragment; the anchor resolves at runtime to the fleet's real (migration-safe) location. A genuine path *outside* the fleet must be declared in the referencing bot's `external_paths`.

```json
{
  "_env_contract": {
    "GITHUB_PAT": {
      "description": "GitHub Personal Access Token",
      "default_tier": "fleet",
      "secret": true,
      "source": "cli:gh-token"
    }
  },
  "_permissions_contract": {
    "tools": ["search_code", "get_issue", "create_pull_request"]
  },
  "github": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-github@2025.4.8"],
    "env": { "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PAT}" }
  },
  "_resolve_as_of": "2026-05-09"
}
```

The underscore-prefixed keys are optional compositor metadata — never written into a bot's `.mcp.json` — so include whichever apply:

- **`_env_contract`** — maps each `${VAR}` placeholder to `{description, default_tier, secret, source, scope, provided_by}`. **`secret` (bool) is REQUIRED on every entry — `generate` refuses a fragment missing it.** It does not mean "is this string sensitive to print". **The test: can the integration AUTHENTICATE without this value? No → `true`. Yes → `false`.** Worked example: `PRINTIFY_SHOP_ID` is `false` because without it you still authenticate fine, you just cannot target a shop — a config failure, not a credential failure. `PRINTIFY_API_KEY` is `true`. Key *paths* are `true` (`GA4_SA_KEY_PATH`, `SNOWFLAKE_PRIVATE_KEY_PATH`): a missing key path is an auth failure. So is an auth principal — `SNOWFLAKE_USER` is `true`, because key-pair auth is (user, key) and the key authenticates nobody without it — while values that say *where* to send a credential (`SHOPIFY_STORE_DOMAIN`, `POSTHOG_HOST`, `SNOWFLAKE_ACCOUNT`) are `false`: that is connectivity, not authentication. 18 of the library's 50 declarations (both surfaces) are `false`: the split is what keeps the fail-loud credential rung from firing on `PORT`, becoming noise, and getting suppressed along with the real alerts. `source` (optional string) names **where the value comes from** so the system can supply it at boot instead of a human pasting it into a `.env` — it is a CLOSED, framework-owned registry (`known_values.KNOWN_CREDENTIAL_SOURCES`: `literal`, `cli:gh-token`, and `mint:github-app` reserved), validated at any tier including a fleet overlay. Entries are whole identifiers rather than a kind plus a free parameter, and that is a security property: the resolver dispatches on the entire string through a fixed per-entry `case` arm, so contract text can never reach command position. **`source` is OPTIONAL — unlike `secret`, omitting it is legal and is the norm** (49 of the 50 declarations). Absent means "a human supplies this value", exactly as today. **Do not add a `source` to an entry just because the field exists, and never invent a registry member to fill it** — an invented entry is precisely what the closed registry exists to prevent, and it would defeat the injection guarantee. `literal` is the explicit spelling of the same opt-out. `default_tier` (one of `host`, `root`, `fleet`, `bot`; default `"fleet"`) is a **placement default — where a value for this var conventionally belongs. It is NOT where the var resolves from.** The runtime sources all four tiers in that order and the most specific one that *assigns* the key wins, so a var declared `fleet` still resolves from `~/.env` if that is the only tier holding it. It was called `tier` and was read as *the* location, which is how a credential placed at the host or bot tier booted correctly and read as missing to every tool (#1226). `root` is declarable — the tier exists and a value can be found there — but warns: it is host-shared and being wound down. The tier a stub is *scaffolded* into follows the equipment that declares it, not this field. `scope` (`"shared"` default, or `"instance"`) decides namespacing for multi-instance bots: `"shared"` vars pass through unchanged, `"instance"` vars get prefixed with the service (and instance) name so multiple instances don't collide — e.g. notion's generic `TOKEN` becomes `NOTION_TOKEN`, or `NOTION_WORK_TOKEN` for a `work` instance (see `mcp_resolve.py::canonical_var_name`). `provided_by` (`"composer"`, or omit): mark a var `"composer"` when the compositor emits it into `bot.conf` from fleet.yaml rather than the operator supplying it (e.g. claudron's `CLAUDRON_VAULT_PATH` from `claudron_vault_path`) — the entry stays in the fragment as self-documentation of the wire config's `${VAR}` reference, but `collect_env_contracts` skips it, so it is never scaffolded into a `.env` (a misleading empty stub) and never false-alarms doctor's env presence check; pairing checks for such vars belong to ecosystem-specific doctor checks instead. `collect_env_contracts` walks every bot's fragments to build the fleet-wide var list used by `.env` scaffolding; `claudlobby host doctor` and the key check read the same fragments through `credentials.declared_by_bot`, which skips `provided_by: composer` vars too.
- **`_permissions_contract`** — `{tools: [...], read_only_tools: [...]}`. `tools` is the full list of MCP tool names the server exposes. Without `read_only_tools`, `_resolve_mcp_permissions` turns a non-empty `tools` into a `mcp__<server>__*` allow-pattern per instance in the bot's `settings.local.json` — all-or-nothing, appropriate for dev-tool servers (github, notion) whose writes are part of normal bot work. With `read_only_tools` (a subset of `tools`), the compositor instead emits one exact `mcp__<server>__<tool>` allow per read-only tool and **never** the server wildcard: reads compose in so headless bots don't wedge on safe-read prompts, while every other tool (catalog writes, order mutations) keeps prompting. The split is enforced at compose time — the paired integration file's `tool_grants` must mirror the read-only set exactly (a wildcard, write-tool, or missing-read entry fails generation with a directional error), a union-layer assert additionally rejects any skill/expertise/guardrail grant covering a non-read tool of the server, and a `read_only_tools` entry missing from `tools` fails too (typo/rename protection). A bot that genuinely needs an unattended write gets it explicitly via fleet.yaml `tool_permissions.allow`. See `shopify.json`/`printify.json` for the read-only shape. Omit the key, or leave `tools` empty, and no permission entry is generated for that server. **Gotcha:** a fragment that exposes tools but ships no `_permissions_contract` produces no allow-pattern, so those `mcp__<server>__*` calls silently hang on the permission prompt when a bot runs unattended — always include the contract for any server whose tools the bot should call on its own.
- **`_global_binary`** — for a fleet's own undated npx fragment only: the shell command name of a globally installed equivalent to the `npx` package (e.g. `mcp-server-github`). When the pinned copy is not installed and this binary is on the bot's `PATH`, the connector launcher runs it with `node` instead of npx (see [How a local server starts](#how-a-local-server-starts)). The pinned copy comes first: it is the fragment's own pin, and a global binary is whatever version someone installed. A dated server never runs it, so no shipped fragment carries it and a dated fragment's is not composed.
- **`_resolve_as_of`** — `"YYYY-MM-DD"`, the day the fragment's pin was last checked (#3399, 1e). The launcher, `host cache warm` and npx or uvx all resolve the package, and everything it depends on, as of the end of that day in UTC, so every computer that installs the fragment gets the same tree, whenever it installs it. An exact pin alone fixes the package, not what it depends on. **Every shipped fragment with a local npx or uvx server carries an exact pin and this date**, and a library test fails without them. **Moving a pin moves its date with it:** set it to the day you checked the new version. **Fragments that name the same exact pin carry the same date** (a library test holds them together), so one copy serves them all: two dates would install the package twice. A fleet's own fragment may leave it out: its server then starts as it did before 1e, and `host doctor`'s `mcp-launch` rung names it. A value that is not a real date is left out with a warning.
- **`_wrapper`** — the file name of a script among the install's runtime scripts (`claudlobby/_runtime_scripts/`) that the server starts inside (#3399, 1e). The connector launcher resolves the server's command as for any other server (its dated copy, else npx or uvx as of the date, the fall back recorded) and then starts the script in place of the server, with that command as its arguments. `github-app.json` uses it: its server is the GitHub server's own npx pin and date, the same as `github.json`'s, so one copy serves both, and `github-app-mcp-wrapper.py` runs it with a fresh App token and respawns it with each new one. The wrapper names no package itself; the same-pin, same-date library test holds the two fragments together. A value that is not a plain file name, or names no script there, stops `generate`, because a server meant to start inside its wrapper must never start without it. A fleet's own fragment that starts `github-app-mcp-wrapper.py` itself (its shape before 1e) gets no command from the launcher, so the wrapper exits at every start; `config validate` warns about it.
- **`_deprecated`** — a one-line note that marks the fragment deprecated and names what replaces it (`printify.json` carries one). A bot that lists a deprecated fragment still composes as before: its server is wired, its `_permissions_contract` still grants its reads and keeps its writes prompting, and the grant-superset gate skips it, so its paired integration need not mirror those reads. `config validate` warns `mcp-deprecated` once, with the note and the bots that list the fragment. A fleet overlay fragment of the same name replaces the whole file, so the mark only applies if the overlay carries it too.

## Testing a key

The hourly key check asks each provider whether a bot's key still does what the bot needs, with the request that [`claudlobby/key_checks.yaml`](../../claudlobby/key_checks.yaml) gives for that key. **A new `secret: true` key needs a row there**, whether a fragment here or an `env_contract:` in `library/integrations/` declares it; `tests/test_key_checks_services.py` fails without one. The file's header defines a row. In short:

- Take the request from the provider's own documentation, and put the page and the day you read it in the row.
- Test what the bot does with the key, with the cheapest request that only reads. Never one that writes, sends a message, spends money or starts a query warehouse.
- Say what the provider's error codes mean where its HTTP status does not: Slack refuses a key with HTTP 200, and Meta answers HTTP 400 to a dead key and to a rate limit alike. An answer the pages do not settle stays `unknown`.
- Where Python's standard library and `openssl` cannot make the request, write why under `not_checked`. The key then reads "Not checked", with that reason. Modal's two keys are the only ones today.
- A value that is not a secret (a host, a project number) gets no row. A check that needs it reads it.

A key that a fleet's own overlay declares has no row, and reads "Not checked".

## How a local server starts

Every server with a `command` starts through `claudlobby/_runtime_scripts/connector-launch.py` (#3399). The composer writes the launcher as the command, by its path in the install, and puts the fragment's own command after `--`. The shipped Slack fragment composes to:

```json
"slack": {
  "command": "<install>/src/claudlobby/_runtime_scripts/connector-launch.py",
  "args": ["slack", "--needs", "SLACK_TOKEN", "--required", "SLACK_TOKEN",
           "--as-of", "2026-05-09", "--",
           "npx", "-y", "slack-mcp-server@1.2.3", "--transport", "stdio"],
  "env": {"SLACK_MCP_XOXP_TOKEN": "${SLACK_TOKEN}", "SLACK_MCP_ADD_MESSAGE_TOOL": "true", "SLACK_MCP_MARK_TOOL": "true"}
}
```

- `--needs` names every operator-supplied `${VAR}` the entry reads, in its `env`, `args`, `url` or `headers`. Names only: no value is written anywhere.
- `--required` names the ones marked `secret: true`, for a shipped fragment. A fleet's own fragment has none, because it may not need every key it declares.
- `--binary` is the fragment's `_global_binary`, for an npx server with no date.
- `--as-of` is the fragment's `_resolve_as_of`, for an npx or uvx server that has one.
- `--wrapper` is the install path of the fragment's `_wrapper` script, when it has one.

At each start the launcher:

1. **Starts nothing when a required key is empty.** The server would otherwise start signed in as nobody. It writes the reason to stderr, so Claude Code shows the server as failed, and records `connector_not_started`, a critical fleet event that shows in the bot's brief. Set the key and restart the bot. A key that some check rejected still starts, because the launcher reads no check.
2. **Starts the server when a key it only needs is empty**, and records `connector_key_empty`.
3. **Runs the server's exact pin from its copy.**
   - A dated npx server runs from `$CLAUDLOBBY_ROOT/state/mcp/npm/<date>/<name>@<version>/`, else through `npx --before=<date>T23:59:59Z`. Its global binary is not used: it is whatever version someone installed, on no date.
   - A dated uvx server runs from the virtual environment at `$CLAUDLOBBY_ROOT/state/mcp/uv/<date>/<name>@<version>/`: the launcher runs the copy's Python on the command's script itself, so no `uv` process stays beside the server. When the copy is missing or its Python is gone, it runs `uvx --exclude-newer <date>T23:59:59Z`.
   - An npx server with no date runs from `state/mcp/npm/<name>@<version>/`, else the fragment's `_global_binary` if it is on the bot's `PATH`, else npx.

   A fall back to npx is recorded as `connector_npx_fallback`, and one to uvx as `connector_uvx_fallback`, each with its reason and the date. npx keeps an `npm exec` process resident beside the server for the server's whole life: on the Pi, 41 of them held 45 MB of memory and 1,388 MB of swap. uvx likewise keeps a `uv` process.
4. **Replaces itself with the server.** It adds no process, and the server's environment and exit status are the server's own. With `--wrapper` it replaces itself with the wrapper instead, which runs the resolved command as its child.

A uvx server with no date, and every other command, starts as composed, after the same key check. A server reached by address (`url`) is written as it is.

A copy is per date. Moving a fragment's date installs a new copy beside the old one, which is left as it is because a running server may have it open, and nothing starts from it for the new date.

`host cache warm` only downloads: it starts no server. It installs every exactly pinned npx package, for every bot, and the virtual environment of every dated exact uvx pin. A dated npm copy installs with `npm install --before <date>T23:59:59Z`; a uv copy with `uv venv --managed-python` (one of uv's own Pythons, which a system upgrade cannot remove) and `uv pip install --exclude-newer <date>T23:59:59Z`. Each is built in a temporary folder beside its final directory and renamed into place only when complete; a folder that a killed install left is removed by the next install beside it. A server with no copy to run (no exact version, a uvx pin with no date, or a package that installs but cannot run from a copy, which is kept so its reason lasts) starts through npx or uvx, so warm downloads its package into that cache instead, as of the fragment's date. npm, npx, uv and uvx get only the variables they need and their own `npm_config_*` and `UV_*` settings, and npm those your own `.npmrc` names, from the shell or the fleet's `.env`, and no connector's key. warm sets no time limit: npm and uv have their own network timeouts. `check-npx-cache.sh` counts what warm would download for the declared bots' composed `.mcp.json` files: a copy that is missing or whose Python is gone, and a package absent from the npx or uvx cache its server starts through. A managed update installs the copies its new version needs before it stops any bot, and the daily `connector-copies` job runs warm. A package no declared bot uses is not counted. `host doctor`'s `mcp-launch` rung reads each bot's composed `.mcp.json`, names every server that would start through npx or uvx, with why the last update could not install its copy, and names every npx or uvx server with no date:

| reason | fix |
|---|---|
| `not installed` | `claudlobby --fleet <fleet> host cache warm` |
| `its Python is gone` | `claudlobby --fleet <fleet> host cache warm`, which replaces the uv copy |
| `not an exact version pin` | pin the fragment. A range or dist-tag would install whatever the registry serves today |
| `entry point is not a plain node script` | none. `node <path>` would drop a shebang's flags, and a non-node bin is not node at all |
| `cannot tell which bin npx would run` | none. npx itself refuses an ambiguous bin |
| `the copy has no '<command>' command` | none from warm. The uvx entry names a command the package does not install; fix the fragment's args |

## Composition

Bots list MCP servers in fleet.yaml: `mcp: [github, notion]` (or, for multi-instance servers, an entry with `instances: [work, personal]`). For each entry, `composer.py::compose_mcp_json` loads the fragment, strips the underscore-prefixed metadata, resolves `${VAR}` placeholders to their canonical instance-scoped names, and writes the remaining server dict into the bot's `.mcp.json` under the key `<name>` (default instance) or `<name>-<instance>` (named instances). The same metadata is read separately to build the bot's tool permissions (`_resolve_mcp_permissions`) and the fleet's env-var contract (`collect_env_contracts`). Pair with `library/integrations/<name>.md` for usage docs.

## Naming

Matches the service name: `github.json`, `notion.json`, `slack.json`.
