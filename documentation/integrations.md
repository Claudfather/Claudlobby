# MCP Server Integrations Guide

Every bot connects to external services via MCP (Model Context Protocol) servers configured in `.mcp.json`. This guide covers setup for each integration.

`.mcp.json` is generated, so don't write it by hand: add the name to the bot's `mcp:` list in `fleet.yaml`, set its variables in `.env` (`chmod 600` a `.env` you make by hand, so it is for your user only), and apply with `claudlobby host update apply`. The JSON blocks below show the shape; the entries claudlobby composes, with their pinned versions, are in `library/connectors/`.

## Core Integrations

### GitHub

Access repos, PRs, issues, code search. The most common integration — nearly every bot needs it.

```json
{
  "github": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-github"],
    "env": {
      "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_your_token"
    }
  }
}
```

**Setup:** GitHub Settings → Developer Settings → Personal Access Tokens → Generate. Scopes: `repo`, `read:org`, `read:user`. Set it as `GITHUB_PAT` in the fleet `.env`; the server receives it as `GITHUB_PERSONAL_ACCESS_TOKEN`.

> **App identity alternative:** for fleet-scope work that shouldn't ride a developer's personal PAT, `mcp: [github-app]` authenticates as a GitHub App installation instead — short-lived (~1h) tokens minted at use time, stable across an org's team changes, and commits land as the App's own bot identity rather than a human's. See [library/connectors/github-app/guide.md](../library/connectors/github-app/guide.md) and the setup runbook, [github-app-setup.md](runbooks/github-app-setup.md). A fleet can equip both `github` and `github-app` side by side during a migration.

### Notion

Task management, databases, kanban boards. See [notion-integration.md](integrations/notion-integration.md) for full guide.

```json
{
  "notion": {
    "command": "npx",
    "args": ["-y", "@notionhq/notion-mcp-server"],
    "env": {
      "NOTION_TOKEN": "ntn_your_integration_token"
    }
  }
}
```

**Setup:** [notion.so/profile/integrations](https://www.notion.so/profile/integrations) → New integration → copy token. Share target pages with the integration.

### Linear

Issue tracking and project management — teams, projects, issues, comments, documents. Linear ships a **hosted** MCP server: nothing to install, no version to track, and every workspace shares the same endpoint — the API key alone decides which one a bot reaches.

```json
{
  "linear": {
    "type": "http",
    "url": "https://mcp.linear.app/mcp",
    "headers": {
      "Authorization": "Bearer your_linear_api_key"
    }
  }
}
```

**Setup:** Linear → Settings → Security & access → API keys → Create key. A key created with the `Read` permission is enough for a read-only bot. Set `LINEAR_API_KEY` in the fleet `.env` — a second workspace is a second `mcp:` instance (e.g. `LINEAR_ACME_API_KEY`), not a different URL. See [library/connectors/linear/guide.md](../library/connectors/linear/guide.md) for the full guide.

### Gmail + Calendar (via `gws.json` / workspace-mcp)

Read, search, draft, and send emails. Calendar events, free/busy, reminders. Uses the `workspace-mcp` tool, registered as server name `gws` in the MCP fragment `library/connectors/gws/connector.yaml`.

> **Note:** The older `gmail.json` fragment has been removed. `gws.json` bundles both Gmail and Calendar in a single server instance.

> **A second, zero-secret path also exists.** Claude's native `gmail` / `google-calendar` connectors (`library/connectors/gmail/guide.md`, `library/connectors/google-calendar/guide.md`) reach the same data with no MCP server and no OAuth client — they authenticate through the Claude account running the bot, not a fleet-managed secret. Equip with `integrations: [gmail]` / `integrations: [google-calendar]` instead of `mcp: [gws]` when you don't need multi-account support or self-hosted secret rotation. Don't equip both paths for the same capability on one bot.

```json
{
  "gws": {
    "command": "uvx",
    "args": ["--from", "workspace-mcp==2.10.2", "workspace-mcp", "--tools", "gmail", "calendar"],
    "env": {
      "GOOGLE_OAUTH_CLIENT_ID": "your_client_id.apps.googleusercontent.com",
      "GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-your_secret",
      "WORKSPACE_MCP_CREDENTIALS_DIR": "/home/user/.google_workspace_mcp/my-email/credentials",
      "USER_GOOGLE_EMAIL": "you@yourdomain.com",
      "WORKSPACE_MCP_PORT": "8000"
    }
  }
}
```

**Setup:**
1. Google Cloud Console → Create OAuth Client (Desktop type)
2. First run triggers OAuth flow — open URL in browser (use SSH tunnel for headless Pi)
3. Credentials saved to `WORKSPACE_MCP_CREDENTIALS_DIR`

**Multiple accounts:** Use different ports and credential dirs for each:
```
Account 1: port 8000, ~/.google_workspace_mcp/personal/credentials
Account 2: port 8001, ~/.google_workspace_mcp/work/credentials
Account 3: port 8002, ~/.google_workspace_mcp/business/credentials
```

The variables to set are `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` (shared), plus `GWS_CREDENTIALS_DIR`, `GWS_EMAIL` and `GWS_PORT`. With `instances:`, each account has its own three, with the account name added, for example `GWS_WORK_PORT`.

**Google Calendar** is included in the `gws` server above — add `"calendar"` to `--tools`. No separate MCP entry needed.

### Slack

Read channels, post messages, reply in threads, mark as read.

```json
{
  "slack": {
    "command": "npx",
    "args": ["-y", "slack-mcp-server", "--transport", "stdio"],
    "env": {
      "SLACK_MCP_XOXP_TOKEN": "xoxp-your-token",
      "SLACK_MCP_ADD_MESSAGE_TOOL": "true",
      "SLACK_MCP_MARK_TOOL": "true"
    }
  }
}
```

**Setup:** Create a Slack app with appropriate scopes (`channels:history`, `chat:write`, etc.) and install to workspace. Copy the user token (`xoxp-...`). Set it as `SLACK_TOKEN` in the bot's own `.env`; the server receives it as `SLACK_MCP_XOXP_TOKEN`.

**Use cases:** Monitor alert channels, reply to threads, post status updates.

## E-Commerce Integrations

### Shopify

Orders, products, customers, inventory. Essential for any e-commerce bot.

```json
{
  "shopify": {
    "command": "npx",
    "args": ["-y", "@ajackus/shopify-mcp-server"],
    "env": {
      "SHOPIFY_ACCESS_TOKEN": "shpat_your_admin_token",
      "SHOPIFY_STORE_DOMAIN": "yourstore.myshopify.com"
    }
  }
}
```

**Setup:** Shopify Admin → Settings → Apps → Develop apps → Create app → Configure Admin API scopes (`read_orders`, `read_products`, `read_customers`, `read_inventory`).

### Printify

Print-on-demand fulfillment, product management, order tracking. Reached through the Printify REST API with the `printify` skill, not an MCP server:

```yaml
skills: [printify]          # library/skills/printify: reads, and draft-first writes
integrations: [printify]    # library/connectors/printify/guide.md: the guide and the env contract
```

```bash
# fleet-tier .env
PRINTIFY_API_KEY=your_printify_token
PRINTIFY_SHOP_ID=your_shop_id
```

The Printify MCP fragment (`library/connectors/printify/connector.yaml`, `@tsavo/printify-mcp`) is deprecated. A bot that still lists `mcp: [printify]` composes as before, and `config validate` warns `mcp-deprecated`.

**Setup:** Printify → Settings → Connections → Generate Personal Access Token. Get shop ID via `curl -s 'https://api.printify.com/v1/shops.json' -H 'Authorization: Bearer YOUR_TOKEN'`.

## Marketing & Advertising

### Meta Ads

Ad-spend ROI across Meta (Facebook/Instagram) ad accounts — campaigns, ad sets, ads, and insights (impressions, clicks, CPC, spend, conversions, ROAS), plus creatives and audience/targeting catalogs. **Read-only by design:** the 19 write tools (create/update/pause campaigns, ad sets, ads) are never registered unless `META_ADS_ENABLE_WRITE_TOOLS` is explicitly set — leave it `false`.

```json
{
  "meta-ads": {
    "command": "npx",
    "args": ["-y", "meta-ads-mcp-server"],
    "env": {
      "META_ADS_ACCESS_TOKEN": "your_meta_ads_access_token",
      "META_ADS_ENABLE_WRITE_TOOLS": "false"
    }
  }
}
```

**Setup:** [developers.facebook.com](https://developers.facebook.com) → Business-type app → add the Marketing API product. In Business Settings → Users → System Users, generate a long-lived token (a non-expiring System User token is strongly preferred over a ~60-day user token) with the `ads_read` scope, then assign the ad account(s) to that System User. Set `META_ACCESS_TOKEN` in the fleet `.env` — the ad-account id (`act_XXXXXXXXX`) is not an env var, it's passed per call as a tool argument. See [library/connectors/meta-ads/guide.md](../library/connectors/meta-ads/guide.md) for the full walkthrough and gotchas.

### Meta Business (Instagram)

Instagram Professional (Business/Creator) account access — profile and account insights, published media performance, comments, hashtag/mention discovery, and **DM conversations** (the customer inbox). Requires the Facebook Login path (a linked Facebook Page), not the newer, Page-less Instagram Login — this server only supports the former.

```json
{
  "meta-business": {
    "command": "npx",
    "args": ["-y", "@mcpware/instagram-mcp"],
    "env": {
      "INSTAGRAM_ACCESS_TOKEN": "your_instagram_access_token",
      "INSTAGRAM_ACCOUNT_ID": "your_instagram_business_account_id",
      "INSTAGRAM_API_VERSION": "v22.0"
    }
  }
}
```

**Setup:** Same Meta for Developers app as above, with the Instagram Graph API (Facebook Login) — the account needs a linked Facebook Page. Generate a long-lived access token (~60-day expiry, no refresh path — renew manually before it lapses) and note the numeric Instagram Business Account ID. Set `INSTAGRAM_ACCESS_TOKEN` and `INSTAGRAM_BUSINESS_ACCOUNT_ID` in the fleet `.env`. **Caution:** unlike Meta Ads, this server has no server-side write-disable switch — its 8 write tools (including `send_dm`) are registered and only the compositor's allow-list keeps them prompt-gated rather than absent. Keep this bot on the default permission mode (`acceptEdits`, without `dangerously_skip_permissions`) so those tools ask first. Compose `pii-protection` on any bot equipping this — a customer inbox is customer PII. See [library/connectors/meta-business/guide.md](../library/connectors/meta-business/guide.md) for the full walkthrough and gotchas.

## Analytics & SEO

### Google Analytics

Read-only GA4 reporting — sessions, users, channels, funnels, realtime activity and on-site behavior — through Google's own server, authenticated with a service-account key (no OAuth, no browser). Each call names its property, and a bot can read exactly the properties the service account is a Viewer on. **Read-only by design:** the server's three write tools exist only when it is started with `--allow-write` or `ANALYTICS_MCP_ALLOW_WRITE`, which the fragment never sets, and a bot is granted its ten read tools.

```json
{
  "google-analytics": {
    "command": "uvx",
    "args": ["--from", "analytics-mcp==1.1.1", "analytics-mcp"],
    "env": {
      "GOOGLE_APPLICATION_CREDENTIALS": "/abs/path/to/ga4-service-account.json"
    }
  }
}
```

**Setup:**
1. Enable both the **GA4 Data API** and **GA4 Admin API** on a GCP project.
2. Create a service account and download its JSON key.
3. Find the property to read (GA4 Admin → Property Settings shows its numeric ID, which is **not** the `G-XXXXXXXXXX` measurement ID wired into the storefront). Accounts often hold more than one look-alike property, so confirm it against the property's data-stream measurement ID.
4. Add the service account as **Viewer** on that property, and only on the properties bots should read (GA4 Admin → Property Access Management — a property grant, separate from GCP IAM).
5. Set `GA4_SA_KEY_PATH` in the fleet `.env`.

Before #3398's fork F17 this connector ran a third-party server that took the property from `GA4_PROPERTY_ID`; that variable now does nothing and can be deleted. See [library/connectors/google-analytics/guide.md](../library/connectors/google-analytics/guide.md) for the full walkthrough and gotchas.

### Google Search Console

Read-only Google Search Console access — organic search queries, pages, impressions/clicks/CTR/position, sitemap status, and URL index inspection, authenticated with a service-account key (reuses the `google-analytics` SA if desired). **Read-only by design:** the five mutating tools stay disabled both server-side and in the compositor's allow-set.

```json
{
  "google-search-console": {
    "command": "uvx",
    "args": ["--from", "mcp-search-console==0.6.0", "mcp-search-console"],
    "env": {
      "GSC_CREDENTIALS_PATH": "/abs/path/to/gsc-service-account.json",
      "GSC_SKIP_OAUTH": "true",
      "GSC_ALLOW_DESTRUCTIVE": "false"
    }
  }
}
```

**Setup:**
1. Verify the property in [Search Console](https://search.google.com/search-console).
2. Enable the **Search Console API** on the service account's GCP project — a separate API from GA4's Data/Admin APIs.
3. Reuse the `google-analytics` service account (or create a new one) and add its `client_email` as a user on the property (Search Console → Settings — the gear icon at the bottom-left of the sidebar — → Users and permissions; use **Full** permission if the bot needs URL Inspection).
4. Set `GSC_SA_KEY_PATH` in the fleet `.env` — point it at the same key file as `GA4_SA_KEY_PATH` to reuse the SA (Search Console authorizes per-property and does not inherit GA4 access, so it still needs adding here explicitly).

See [library/connectors/google-search-console/guide.md](../library/connectors/google-search-console/guide.md) for the full walkthrough and gotchas.

### PostHog

Read-only product analytics — funnels, trends, saved insights, event/property definitions, and ad-hoc HogQL/SQL queries against a single pinned project, authenticated with a read-scoped Personal API Key. **Read-only by design:** the endpoint is requested with `readonly=true`, so create/update/delete tools are never registered.

```json
{
  "posthog": {
    "command": "npx",
    "args": [
      "-y",
      "mcp-remote",
      "https://mcp.posthog.com/mcp?mode=tools&readonly=true&project_id=12345",
      "--header",
      "Authorization:Bearer phx_your_api_key"
    ]
  }
}
```

**Setup:** PostHog → Settings → Personal API keys → create one with the **"MCP server"** preset, scoped to read-only. Find the numeric project ID under PostHog → Settings → Project (not the `phc_…` web-analytics token, and not the `phx_…` API key itself). Set `POSTHOG_API_KEY`, `POSTHOG_HOST` (`mcp.posthog.com` for US Cloud, `mcp-eu.posthog.com` for EU), and `POSTHOG_PROJECT_ID` in the fleet `.env`. See [library/connectors/posthog/guide.md](../library/connectors/posthog/guide.md) for the full walkthrough and gotchas.

## Smart Home & IoT

### Home Assistant

Control lights, switches, sensors, automations. Requires HA reachable from the host. The entry runs the community server hass-mcp, pinned to one release, over stdio through `uvx`, so the host needs `uv`. HA's built-in MCP server (`/api/mcp`) is not used. `library/connectors/homeassistant/guide.md` names the tools, what the token can reach, and the REST calls to use when the server does not connect.

```json
{
  "homeassistant": {
    "command": "uvx",
    "args": ["--from", "hass-mcp==0.6.0", "hass-mcp"],
    "env": {
      "HA_URL": "http://localhost:8123",
      "HA_TOKEN": "your_long_lived_access_token"
    }
  }
}
```

**Setup:** HA dashboard → Profile → Security → Long-Lived Access Tokens → Create.

### Docker

Manage containers on the Pi — list, start, stop, logs, images.

```json
{
  "docker": {
    "command": "npx",
    "args": ["-y", "docker-mcp"]
  }
}
```

**Setup:** No token needed — uses local Docker socket, which the bots' user must be able to reach. The usual way is the `docker` group: `sudo usermod -aG docker $USER`.

**The `docker` group is root by another name.** A member can start a container that mounts `/` and act as root inside it, so once your user joins, every bot on the host has root, whatever the `sudo` rules say. Docker's [post-install notes](https://docs.docker.com/engine/install/linux-postinstall/) give the same warning, and the README's [Safety model](../README.md#safety-model) lists the other rights a bot inherits from your account. The alternative is [rootless Docker](https://docs.docker.com/engine/security/rootless/), which runs the daemon as your user, so a container gets no more than your account has. Its socket is not at `/var/run/docker.sock`, so check that the server finds it before you rely on it.

## Productivity

### Granola (Meeting Transcripts)

Access meeting notes and transcripts from Granola.

```json
{
  "granola": {
    "command": "npx",
    "args": ["-y", "mcp-remote", "https://mcp.granola.ai/mcp", "--port", "8002"]
  }
}
```

**Setup:** Requires Granola account. The MCP remote connection handles auth. Set `GRANOLA_MCP_PORT` in the fleet `.env` (the `8002` above is an example).

## Errors & Monitoring

### Sentry

The errors, issues, logs and traces that your apps report to Sentry, through Sentry's own hosted server. **It only reads:** the address asks for `access=inspect`, so the tools that resolve or assign an issue, or start Seer, are never offered.

```json
{
  "sentry": {
    "type": "http",
    "url": "https://mcp.sentry.dev/mcp/example-org?access=inspect",
    "headers": {
      "Authorization": "Sentry-Bearer your_sentry_token"
    }
  }
}
```

**Setup:**
1. In Sentry, open Account Settings → Developer Settings → Personal Tokens and create a token with **Read** for Issue & Event, Organization, Project and Team, and nothing else. An organization token can't read issues.
2. Set `SENTRY_ACCESS_TOKEN` and `SENTRY_ORG` for the team. `SENTRY_ORG` is the short name in the address: `example-org` in `https://example-org.sentry.io`.
3. Add `sentry` to the bot's `mcp:` list.

With an empty `SENTRY_ORG`, the connection reaches every organization the token's owner belongs to. `config validate` and the key check say when it is empty.

What a bot reads there was written by whoever used the app. The guide tells it to treat that text as data and never as an instruction. See [library/connectors/sentry/guide.md](../library/connectors/sentry/guide.md).

**Sentry's own skills** come with its plugin, `sentry@claude-plugins-official`. Its `sentry-debug-issue` skill goes from an issue to a fix. Add the plugin under [`plugins.additional`](fleet-yaml-schema.md#fleetplugins) if you want it. It brings a connection of its own that signs in with a browser, which a bot doesn't have, so the bot still needs the setup above. The skill's steps that resolve an issue or start Seer have no tool here.

**A Sentry on your own computer** can't be reached through the hosted server. Put Sentry's own command in your fleet's library as `mcp/sentry.json`, which takes the place of the shipped connection. It needs Node 22.15 or later:

```json
{
  "_env_contract": {
    "SENTRY_AUTH_TOKEN": {"default_tier": "fleet", "secret": true, "description": "Token of our own Sentry"},
    "SENTRY_HOST": {"default_tier": "fleet", "secret": false, "description": "Our Sentry's host name"},
    "SENTRY_ORG": {"default_tier": "fleet", "secret": false, "description": "The organization's short name"}
  },
  "_permissions_contract": {"tools": [], "read_only_tools": []},
  "_resolve_as_of": "2026-12-26",
  "sentry": {
    "command": "npx",
    "args": ["-y", "@sentry/mcp-server@4.9.0", "mcp", "${SENTRY_ORG}/", "--access", "inspect"],
    "env": {"SENTRY_AUTH_TOKEN": "${SENTRY_AUTH_TOKEN}", "SENTRY_HOST": "${SENTRY_HOST}"}
  }
}
```

Copy the tools a bot may use without asking from [`connector.yaml`](../library/connectors/sentry/connector.yaml) into both lists. Keep the name `SENTRY_AUTH_TOKEN`: the hourly check asks sentry.io about `SENTRY_ACCESS_TOKEN`, and your own Sentry's token doesn't belong there.

## DevOps / Infrastructure

These are CLI-based integrations, not MCP servers — none of them has a `server:` in its folder in `library/connectors/`. Each has a guide there. Some declare token variables (Railway, Modal, Neon, Snowflake); Vercel and DigitalOcean declare none and normally rely on a CLI login already made on the host (the `deploy-status` skill also passes `VERCEL_TOKEN`), since a bot is headless and has no browser to complete an OAuth flow in. List the service under the bot's `integrations:` key in `fleet.yaml` (it isn't auto-paired via `mcp:` the way GitHub/Notion/etc. are) — see [library/connectors/README.md](../library/connectors/README.md) for the full mechanism.

### Vercel

Deployments, domains, environment variables.

**Skills:** `/claudna:vercel status` (deployments, domains, env vars), `/claudna:vercel logs` (view/debug logs), `/claudna:vercel deploy` (deploy to production or preview).

**Setup:** the host's Vercel CLI needs to already be logged in as the right user (`vercel whoami` to check) — this is a one-time host-level login, not a per-bot token. See [library/connectors/vercel/guide.md](../library/connectors/vercel/guide.md).

### Railway

Services, deployments, environments, logs.

**Skills:** `/claudna:railway status` (service overview), `/claudna:railway logs` (view/debug logs), `/claudna:railway deploy` (deploy/update services).

**Setup:** set `RAILWAY_PERSONAL_TOKEN` (ACCOUNT-scoped — answers `me`, reaches every workspace) and/or `RAILWAY_PERSONAL_PROJECT_TOKEN` (WORKSPACE-scoped — answers `projects`, cannot answer `me`) — fleet-tier env vars, no `railway login` needed. The split is scope, not which workspace. See [library/connectors/railway/guide.md](../library/connectors/railway/guide.md).

### Modal

Serverless GPU/CPU compute — deployed apps, functions, containers.

**Skills:** `/claudna:modal status` (workspace overview), `/claudna:modal logs` (view/debug logs), `/claudna:modal deploy` (deploy apps).

**Setup:** set `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` (one token pair, both needed) in the fleet `.env`, or use a host login (`modal token set`). See [library/connectors/modal/guide.md](../library/connectors/modal/guide.md).

### Neon (PostgreSQL)

Database branches, queries, project management.

**Skills:** `/claudna:neon info` (schema overview), `/claudna:neon query` (run SQL), `/claudna:neon branch` (create/list/delete branches — copy-on-write, cents per branch).

**Setup:** set `NEON_API_KEY` — fleet-tier env var, no `neon auth` needed. For an account in an organization, set `NEON_ORG_ID` too. See [library/connectors/neon/guide.md](../library/connectors/neon/guide.md).

### DigitalOcean

Droplets, apps, databases.

Raw `doctl` commands (`doctl compute droplet list`, `doctl apps logs <id>`, `doctl databases list`) — no clauDNA skill wrapper yet. Assumes `doctl` is already authenticated on the host; see [pi-setup-guide.md](runbooks/pi-setup-guide.md) for the install/auth steps. See [library/connectors/digitalocean/guide.md](../library/connectors/digitalocean/guide.md).

### Snowflake

Warehouse queries and schema exploration.

**Skills:** none shipped by name; use any Snowflake domain skill or agent the bot has, otherwise `snowsql`.

**Setup:** RSA key-pair auth via a 7-var env-contract — `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USER`, `SNOWFLAKE_ROLE`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_DATABASE`, `SNOWFLAKE_PRIVATE_KEY_PATH`, `SNOWFLAKE_PRIVATE_KEY` — no dbt or `profiles.yml` involved. **READ ONLY by default:** SELECT queries only, unless a human explicitly approves DDL/DML. See [library/connectors/snowflake/guide.md](../library/connectors/snowflake/guide.md).

## Security

### GitGuardian

Secret incidents: the secrets GitGuardian detected in the repositories it monitors. One entry equips a bot, through GitGuardian's REST API rather than an MCP server:

```yaml
integrations: [gitguardian]   # library/connectors/gitguardian/guide.md: brings the gitguardian skill and the secret-incidents protocol
```

**Setup:** set `GITGUARDIAN_API_KEY` in the equipped bot's own `.env` (the bot tier, so no other bot holds it): a personal access token with the `incidents:read` scope only. An EU workspace also sets `GITGUARDIAN_API_URL=https://api.eu1.gitguardian.com`. The skill's helper sends only GET requests on the incident routes, whatever the token's scopes: the bot lists and triages incidents, and the operator closes them in GitGuardian's dashboard. Removing the entry leaves the token's line in the bot's `.env`, so delete that line and revoke the token too. See [library/connectors/gitguardian/guide.md](../library/connectors/gitguardian/guide.md).

## Integration Patterns

### Lean Bots (1-2 MCP servers)

Worker bots that do one thing well:
- **Code reviewer:** GitHub only
- **Engineer bot:** GitHub + Slack (for context)

### Medium Bots (3-5 MCP servers)

Specialist bots with domain focus:
- **Business bot:** Shopify + Printify + Gmail + Notion
- **Work engineer:** GitHub + Slack + Notion

### Full-Stack Bots (6+ MCP servers)

Manager/assistant bots with broad capabilities:
- **Personal assistant:** GitHub + Notion + Gmail + Calendar + Home Assistant + Slack + Docker

### Resource Impact

Each MCP server adds ~50-100 MB RAM. Keep worker bots lean:

| MCP Count | Approx RAM Impact | Recommendation |
|-----------|-------------------|----------------|
| 1-2 | ~100-200 MB | Worker bots |
| 3-5 | ~200-400 MB | Specialist bots |
| 6-10 | ~400-800 MB | Manager bots only |
