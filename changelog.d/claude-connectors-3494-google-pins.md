### Fixed — the Google Analytics and Search Console connectors start again (#3494)

Both shipped servers had stopped starting with nothing changed here: `google-analytics-mcp==2.8.1` and `mcp-search-console==0.3.2` set no upper bound on `mcp`, so once `mcp` 2.0 was published every fresh install got a release they could not import. The Search Console fragment now pins `mcp-search-console==0.6.0`, which requires `mcp[cli]>=1.27.2,<2`; it still offers every tool the fragment grants, and the grants are unchanged.

### Changed — the Google Analytics connector runs Google's own server (#3398, fork F17)

The `google-analytics` connector now runs `analytics-mcp==1.1.1`, published by Google Analytics, in place of the third-party `google-analytics-mcp`. That server reported usage to its author's gateway unless turned off, including the `intent` text a bot passed to `get_ga4_data`, and its results could carry an update notice no setting turned off. Google's server talks only to Google, asks only for the `analytics.readonly` scope, and has no write tools unless started with `--allow-write`, which the fragment never passes. A bot is granted its ten read tools, among them realtime, funnel and conversions reports that the old server lacked.

**What to do:** each call now names its property, and a bot can read every property the service account is a Viewer on. Before you update, remove the service account from any GA4 property its bots should not read (GA4 Admin → Property Access Management). `GA4_PROPERTY_ID` no longer does anything; delete it from the fleet `.env`. Fleet files that list `google-analytics` need no change. The new server uses about 210 MB of memory at start, against 135 MB for the old one.
