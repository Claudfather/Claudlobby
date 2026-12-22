### Added — the key check tests every service's key (#3400)

The hourly key check, and `claudlobby --fleet F host credentials check`, now
test the keys of GitGuardian, Google Analytics, Google Search Console, Google
Workspace, Home Assistant, Linear, Meta Ads, Meta Business, Neon, Notion,
PostHog, Printify, Shopify, Slack and Snowflake. These keys read "Not checked"
before. Each test is one read-only request for what the bot does with the key,
taken from the provider's own documentation, so a key that is valid but lacks a
permission, or reaches nothing, reads "lacks permission". No test writes, sends
a message, spends money or starts a query warehouse.

- PostHog is asked in both of its regions. The one that accepts the key settles
  the region. A self-hosted PostHog, set as `POSTHOG_BASE_URL`, is asked at that
  address alone. A server pointed at a proxy other than PostHog Cloud's reads
  "unknown", and the key is not sent.
- A private key (Google's service accounts, Snowflake's users) signs here with
  `openssl` and is never sent.
- A Snowflake bot needs either `SNOWFLAKE_PRIVATE_KEY_PATH` or
  `SNOWFLAKE_PRIVATE_KEY`. The one it does not use no longer reads "missing".
- Google Workspace's client ID and secret are tested. Each person's own sign-in
  is not, and a passing answer says so.
- Modal's two keys still read "Not checked", now with the reason: Modal
  publishes no web API that reads a token.
- A value is sent only in a form a shell and the check read alike: in single
  quotes, in double quotes with no `$`, backtick, backslash or `!`, or in
  plain characters, perhaps followed by a comment. A key file's path may begin
  with `~/` or `$HOME/`. Any other form, a relative path, or a level line the
  check's reader skips that may set the key reads "unknown", says why, and is
  not sent. A key set without `export` on a line that start-bot.sh does not
  export (one holding `$(`, a backtick, `|` or `;`) reads "missing".
- `SHOPIFY_STORE_DOMAIN` must be a `*.myshopify.com` host, `SNOWFLAKE_ACCOUNT`
  letters, digits, `_`, `.` and `-`, and `POSTHOG_PROJECT_ID` a number. Any
  other value reads "unknown", and the key is not sent. With
  `POSTHOG_PROJECT_ID` set, PostHog is asked for that project alone, and a
  project it cannot find names `POSTHOG_PROJECT_ID`.
- Snowflake refuses every bad token with code 390144. When this computer's
  clock is more than 30 seconds off Snowflake's, that reads "unknown" and names
  the clock; otherwise "rejected", naming the key, the account and the user.
  A key that is not RSA reads "unknown".
- An empty Notion search reads "unknown", since Notion's search can lag behind
  a newly shared page. Search Console's quota and limit refusals read "no
  answer".
- Only `openssl`'s exit status 1 says a private key is wrong. Any other failure
  reads "unknown".

A key that has stopped working opens a key problem on the first run after the
update. Every secret key a library fragment or integration declares must now
have a check or a written reason in `claudlobby/key_checks.yaml`, and a test
fails without one.
