---
title: Google Analytics
type: mcp
env_contract:
  GA4_SA_KEY_PATH:
    description: Absolute path to the GA4 service-account JSON key file (gitignored)
    default_tier: fleet
    secret: true
tool_grants:
  - "mcp__google-analytics__get_account_summaries"
  - "mcp__google-analytics__get_property_details"
  - "mcp__google-analytics__get_custom_dimensions_and_metrics"
  - "mcp__google-analytics__list_key_events"
  - "mcp__google-analytics__list_property_annotations"
  - "mcp__google-analytics__list_google_ads_links"
  - "mcp__google-analytics__run_report"
  - "mcp__google-analytics__run_realtime_report"
  - "mcp__google-analytics__run_funnel_report"
  - "mcp__google-analytics__run_conversions_report"
---

# Google Analytics

Read-only GA4 reporting via the **Google Analytics Data and Admin APIs**. Backed by
Google's own server, `analytics-mcp` —
<https://github.com/googleanalytics/google-analytics-mcp> (PyPI: `analytics-mcp`) —
launched with `uvx`. Bots pull sessions / users / channels / funnels / realtime
activity using a service-account key: no OAuth dance, no browser. Each call names
its property; the properties the service account can read are the ones a bot can
read.

**Server choice:** Google's server since 2026-12-16 (#3398, fork F17). It is
published by Google Analytics' own GitHub organization, read-only unless started with
`--allow-write` or `ANALYTICS_MCP_ALLOW_WRITE` (the fragment sets neither, so its
three write tools do not exist), asks Google only for the `analytics.readonly`
scope, and talks to no one but Google: no telemetry, no update check. It replaced
`google-analytics-mcp` (surendranb), which reported usage to its author's gateway
unless turned off, added an update notice no setting could turn off, and pinned one
property through `GA4_PROPERTY_ID`. Trade-off: it is heavier, with 64 packages
including Google's Agent Development Kit, and about 210 MB of memory at start against
135 MB for the old server (measured offline, 2026-12-16).

## Auth model

- **Service account, Viewer on exactly the properties a bot should read.** A GCP
  service account with a JSON key, granted **Viewer** on each GA4 *property* a bot
  may read, and on nothing else. No user OAuth. **That grant is the boundary:**
  there is no property setting in `.env`, so a service account that can read five
  properties gives every bot equipped with it all five.
- **`GA4_SA_KEY_PATH`** → the server's `GOOGLE_APPLICATION_CREDENTIALS`: absolute path
  to the JSON key, a fleet-tier `.env` var. Keep it **outside git** (e.g.
  `local/<fleet>/.secrets/<name>.json`, `chmod 600`). **Never commit the key or print
  its contents.**
- **Rotate** with `claudlobby --fleet TEAM connector keys set GA4_SA_KEY_PATH --file NEW.json`,
  which offers the restarts. Delete the old key in GCP IAM when its last lines say so.
- **Coming from the old server:** `GA4_PROPERTY_ID` no longer does anything; delete it
  from the fleet `.env`. Before the update, check the service account's grants in
  GA4 Admin → Property Access Management, and remove any property its bots should
  not read: the env var used to narrow it, and nothing narrows it now.

## Setup walkthrough (full, generalized)

1. **GCP project.** Use an existing project or create one (`your-project`). This is the
   project the service account and API quota live in.
2. **Enable BOTH GA4 APIs on that project** (APIs & Services → Library, or
   `gcloud services enable`):
   - `analyticsdata.googleapis.com` — **GA4 Data API** (every `run_*` report).
   - `analyticsadmin.googleapis.com` — **GA4 Admin API** (`get_account_summaries`,
     `get_property_details` and the `list_*` tools).

   > **Gotcha (bites everyone):** if an API is not enabled, every call 403s with
   > `SERVICE_DISABLED` — *"… API has not been used in project N … before or it is
   > disabled."* It's easy to enable only one of the two, or to enable them on a
   > different project than the service account uses. Enable **both**, on the SA's
   > project; enabling propagates within a few minutes.
3. **Create a service account** in that project (IAM & Admin → Service Accounts),
   e.g. `svc@your-project.iam.gserviceaccount.com`.
4. **Download its JSON key** (Keys → Add key → JSON). Store it gitignored
   (`local/<fleet>/.secrets/<name>.json`, `chmod 600`) — never commit it.
5. **Find the RIGHT property.** This is the #1 GA4 wall: an account often holds
   several look-alike properties (a real store property and a dead one auto-created
   by a link-in-bio tool), and the wrong one gets wired first. The property ID is
   **not** the `G-XXXXXXXXXX` measurement ID (see gotchas). Find and confirm it:
   - **Read the ID:** GA4 **Admin → Property Settings → Property details** shows the
     numeric property ID.
   - **Confirm it's the store's, by data stream:** GA4 **Admin → Data Streams →** the
     web stream **→** its **Measurement ID**. The right property is the one whose
     stream Measurement ID equals the `G-XXXXXXXXXX` **actually installed on the live
     store** (view the storefront's gtag, or check the theme / tag config).
6. **Add the service account as Viewer on that property, and only on the properties
   bots should read** (GA4 Admin → Property Access Management → add
   `svc@your-project.iam.gserviceaccount.com` with the **Viewer** role). This is a
   *GA4 property* grant, separate from GCP IAM.
7. **Set the one `.env` var** (fleet `.env`, gitignored): `GA4_SA_KEY_PATH`.
8. **Wire the MCP** — add `google-analytics` to a bot's `mcp:` list, then the operator's `host update apply` (see *Equipping a bot*). The first `uvx` run downloads the package into
   the uv cache — warm it once so first bot use isn't slow.

## Navigating the GCP Console (service-account setup)

Steps 1–6 span the Google Cloud Console (<https://console.cloud.google.com>) and
the GA4 Admin UI, both easy to get lost in — everything in the Cloud Console is
**per-project**, so watch the project selector.

**The service-account setup, as an ordered checklist.** Do these in order; skip or
misplace any one and you get a `403` whose message usually names the missing step
("API has not been used…", "permission denied on the property"):

1. **Enable the API(s)** — GA4 needs **two**: the **Data API**
   (`analyticsdata.googleapis.com`) for reports *and* the **Admin API**
   (`analyticsadmin.googleapis.com`) for the property tools. Enabling one and missing
   the other is the classic trap. (GSC needs the Search Console API; PostHog and Meta
   Ads need none of this — just a token, no console at all.)
2. **Create the service account**, and **download its JSON key**.
3. **Grant the SA on the property** — GA4 **Admin → Property Access Management**, add
   its `client_email` as **Viewer**. This is a GA4-property grant, *not* GCP IAM, and
   it's the step people miss.

**Where to click (Cloud Console):**

- **Select the right project first** — the picker is the dropdown at the top-left,
  next to "Google Cloud." APIs, service accounts, and keys all live inside the
  selected project; doing a step in the wrong project is a common *silent* failure.
- **Enable an API:** APIs & Services → Library → search the name → click it →
  **Enable**.
- **Create a service account:** APIs & Services → Credentials → Create credentials →
  Service account.
- **Download its key:** click the service account → Keys → Add key → **JSON** →
  download. That JSON file *is* the secret — gitignore it, never commit it.
- **Confirm what's enabled:** APIs & Services → **Enabled APIs & services** lists
  everything currently on — the fastest way to check you didn't miss one.

## Common operations

The server offers 10 tools (1.1.1), all marked read-only, and the fragment grants all
10. Every tool but `get_account_summaries` takes a `property_id`: `123456789` or
`properties/123456789`.

- **`get_account_summaries`** — the accounts and properties the service account can
  read, with their IDs. Start here when the task doesn't name the property.
- **`get_property_details`** — a property's settings: name, time zone, currency.
- **`get_custom_dimensions_and_metrics`** — the property's own custom fields, to use
  beside GA4's standard dimension and metric names.
- **`run_report`** — the workhorse: dimensions, metrics, date ranges, filters,
  ordering and limits (e.g. last-28-day `sessions` / `activeUsers` by
  `sessionDefaultChannelGroup`).
- **`run_realtime_report`** — activity in the last 30 minutes.
- **`run_funnel_report`** — step-by-step drop-off through a sequence of events or
  pages.
- **`run_conversions_report`** — a report over key events (conversions).
- **`list_key_events`** / **`list_property_annotations`** / **`list_google_ads_links`**
  — the property's key events, its annotations (launches, outages, campaigns) and its
  linked Google Ads accounts.

Typical flow: `get_account_summaries` for the property ID (or take it from the
task) → `get_custom_dimensions_and_metrics` if the report needs a custom field →
`run_report`.

## Gotchas

- **Property ID ≠ Measurement ID.** The Data API wants the *numeric property ID*
  (e.g. `123456789`). The `G-XXXXXXXXXX` wired into the storefront gtag is the
  *data-stream measurement ID* — a different identifier. Passing `G-…` to the API
  fails.
- **Wrong-property / same-name trap.** A store often has more than one GA4 property
  with a nearly identical display name — e.g. a real store property AND a junk
  secondary property auto-created by a link-in-bio tool (hoo.be, Linktree, etc.),
  both under the same account ("Property of …"). **Display name is not reliable.**
  Grant the service account only the store's property, confirmed by its data
  stream's `measurementId` (setup step 5), so a bot cannot pick the other. If
  `get_account_summaries` still lists more than one, run `run_report` with the
  `hostName` dimension — the store property reports your storefront domain; the junk
  one reports the link-in-bio domain. Reporting on the wrong property = a bot
  reporting on junk traffic that looks plausible. The mirror-image failure is wiring
  the wrong `G-XXXXXXXXXX` into the *storefront itself* — analytics then looks
  configured but the intended property never populates; confirm the installed
  measurement ID against the stream of the property you granted.
- **Both APIs must be enabled** (see setup). With only the Data API, reports work but
  `get_account_summaries` and the other property tools 403.
- **Prefer `uvx`.** The package is Python (`requires-python >=3.10`);
  `uvx --from analytics-mcp==1.1.1 analytics-mcp` is explicit. Host needs `uv`/`uvx`
  + Python ≥3.10.
- **The pin fixes this package, not what it pulls in.** A server that sets no upper
  bound on `mcp` can stop starting when `mcp` publishes a new major release, with
  nothing changed here: the server this replaced did exactly that (#3494). 1.1.1
  requires `mcp>=2.3.0,<3`. On a bump, start the new pin from an empty uv cache, list
  its tools, and check that each one is still marked read-only before moving the
  fragment.
- **Never set `ANALYTICS_MCP_ALLOW_WRITE`.** It adds three write tools (create a key
  event, a custom dimension, an annotation) and asks Google for the edit scope. A
  bot that needs one of those changes asks a person to make it in GA4 Admin.
- **Consent-gating → near-zero data is normal right after go-live.** GA4 collection
  fires only after cookie consent, and only once the stream is live — a fresh
  property returns small/empty reports. A successful authenticated `200` is the proof
  the integration works, not the row count.
- **The gtag is client-injected — don't verify it from raw HTML, and expect a
  backfill lag.** The `G-XXXXXXXXXX` tag loads client-side (and only post-consent),
  so it is **not** in the page's raw HTML — "View Source" or a plain `curl` won't
  find it, and that absence does *not* mean it's broken. To prove the tag fires, run
  `run_realtime_report` during a consented visit (open the store, accept cookies), or
  watch GA4 UI **Reports → Realtime**. Historical `run_report` results then lag
  ~24–48h while GA backfills, which is normal, not a failure.

## Failure modes

- **`403 SERVICE_DISABLED`** (*"… API has not been used in project … or it is
  disabled"*) → the Data and/or Admin API isn't enabled on the project. Enable it,
  wait a few minutes.
- **`403 PERMISSION_DENIED`** (not service-disabled) → the service account lacks
  Viewer on the property the bot named, or the bot named a property it can't see.
  `get_account_summaries` lists the properties it can read; re-check Property Access
  Management.
- **`get_account_summaries` returns nothing** → the service account has no property
  grant yet (setup step 6).
- **Empty / mismatched data** → likely the wrong property (same-name trap), or
  genuinely no traffic yet.
- **`uvx: command not found` / Python errors** → host missing `uv` or Python ≥3.10.

## When NOT to use this

- **Editing GA4 config** (streams, custom dimensions, key events) → this connector is
  read-only by design; use the GA4 Admin UI/API directly.
- **Orders / revenue that already live in Shopify** → the Shopify MCP's sales and
  conversion reports are the source of truth for commerce numbers; GA4 is for
  traffic, acquisition channels, and on-site behavior.

## Equipping a bot

In `fleet.yaml`, add the server to the bot's `mcp:` list:

```yaml
bots:
  your-bot:
    mcp: [github, shopify, google-analytics]
```

Set the fleet `.env` var (gitignored — the real value lives only there):

```
GA4_SA_KEY_PATH=/abs/path/to/local/<fleet>/.secrets/<name>.json
```

Then the operator applies the reviewed change with `claudlobby host update apply FULL_COMMIT`
from a shell outside any bot session. The 10 read-only tools compose in as auto-allowed
`mcp__google-analytics__*` reads; the server's write tools do not exist without
`--allow-write`, which the fragment never passes. `claudlobby host doctor` flags
`GA4_SA_KEY_PATH` if missing. Give a bot the property ID in its brief or task when the
service account can read more than one property.
