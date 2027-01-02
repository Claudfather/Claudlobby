# GitHub App installation-token setup

End-to-end guide for giving a fleet its own **GitHub App identity** instead of a shared
personal PAT. The bot commits, pushes, and calls the API as `<slug>[bot]` — an identity
independent of any human account, so it can be held to branch protection **even when the
human operating it is an org admin**, and a leaked token dies in about an hour instead of
living until someone rotates it.

This is App-auth (epic #1270). It is **opt-in and dormant**: a fleet that declares no
`github_app:` composes exactly as before.

## Why installation tokens

- A personal PAT scopes to one human's repo access — it misses org repos that human is not
  on, and it rotates when they rotate it. Every bot action reads as that human.
- A GitHub App installs on the orgs/repos it needs. Its **installation tokens** are stable
  across team changes, scoped to the install, and short-lived (~1 hour). The fleet mints a
  fresh one at use time; nothing long-lived sits in `.env`.
- Because the bot is a distinct identity, a branch-protection ruleset can bind it
  specifically — the admin's bypass does not extend to the App.

## Prerequisites

- `openssl`, `curl`, `jq` on the host. **`openssl` is the one new prerequisite** App-auth
  adds (it signs the App JWT — no Python/PyJWT install); it ships preinstalled on macOS and
  Raspberry Pi OS. `git`, `python3`, `node` are already fleet prerequisites.
- A host already brought up per [`mac-mini-setup-guide.md`](mac-mini-setup-guide.md) or
  [`pi-setup-guide.md`](pi-setup-guide.md).
- Admin access to the GitHub org to create the App and set branch protection.

## The short way: Steps 1 and 3 in a browser

At the screen of the host, for a team that was started before:

```bash
claudlobby --fleet TEAM connector link github
```

A browser opens with a page of this computer. Type the code from the terminal, say whose repositories the team works in, and
confirm the App on GitHub's page, which has everything filled in: the permissions of Step 1, no webhook, and only that account
can install it. Then choose its repositories. Sign in to GitHub in that browser first. For an organization you have to be one of
its owners.

- **Where the key is:** in a file under the installation's `state/keys/TEAM/`, which only your user can open. The bots run as
  that user, so they can read it too. Its path and the App's two numbers are in the team's `.env`. This computer gets the key
  from GitHub itself. No page, log or message has it.
- **When you close the page or stop the command halfway:** before you confirm at GitHub, nothing has changed. After that this
  computer saves the key as soon as it has it, and the same command goes on from there later. If it stopped after GitHub made the
  App and before the key was saved, that App is of no use here: delete it at GitHub, or have GitHub make a key for it on the App's
  page and link it with `--existing` (Step 3). The command says so whenever that can be.
- **What is left:** the lines of Step 4, which it says at the end, and the branch protection of Step 2.

Over SSH and on a computer without a screen, go on with Step 1.

## Step 1 — create the GitHub App

Go to `https://github.com/organizations/<org>/settings/apps/new` and set:

| Field | Value |
|---|---|
| GitHub App name | A globally-unique slug, e.g. `my-fleet-bot`. This becomes the bot identity `my-fleet-bot[bot]`. |
| Homepage URL | Anything, e.g. `https://example.com`. |
| Webhook | **Uncheck Active** — this App vends tokens, it does not receive events. |

**Repository permissions** (least privilege for a code-contributing bot):

| Permission | Level | Why |
|---|---|---|
| Contents | Read and write | push branches, read files |
| Pull requests | Read and write | open PRs, comment, review |
| Issues | Read and write | file and update issues |
| Commit statuses | Read and write | show `Team review` on the commit a bot reviewed (`claudlobby task review`) |
| Checks | Read-only | see whether the checks passed |
| Actions | Read-only | read why one failed |
| Metadata | Read-only | mandatory, auto-selected |

Grant nothing else unless a fleet workflow needs it. An App made before this list held
"Commit statuses" needs it added (App settings → Permissions), and the App's owner has to approve
the change on GitHub for each installation. Until then a review is still posted and reported, and
only the status is missing.

Then:

1. **Generate a private key** (App settings → Private keys → Generate). A `.pem` downloads.
   Treat it as the crown jewel — it mints tokens indefinitely and never expires. Bots run
   as the installation's OS user ([safety model](../../README.md#safety-model)), which can
   read this key once it is on the host, so install the App only where the fleet should work.
2. **Install the App** on the target org (App settings → Install App → pick repos or *All
   repositories* per your policy). Installing does not change the Installation ID later.
3. **Keep two things** for Step 3:
   - **App ID** — the numeric value at the top of the App settings page (NOT the Client ID
     `Iv23li…` below it).
   - the **private-key `.pem`**, copied to the host.

## Step 2 — branch protection on bot-accessible repos

The status `Team review` protects nothing: a bot can set it itself, the reviewed bot included. Only a
person's own approval is independent, so require that one.

This is the layer that mechanism-enforces "the bot cannot push to main" and "the bot cannot
merge its own unreviewed PR", independent of the operator's admin powers. On each repo the
App can write (Settings → Rules → Rulesets → New branch ruleset), or import
[`../examples/prevent-main-push-ruleset.json`](../examples/prevent-main-push-ruleset.json)
and adjust:

- Target: the default branch.
- Rules: restrict deletion, restrict non-fast-forward, require a pull request with **at
  least 1 approving review**.
- Also turn on **Dismiss stale pull request approvals when new commits are pushed** and
  **Require approval of the most recent reviewable push**, so an approval covers the commits
  that merge. The example JSON leaves both off.
- **Bypass list: do NOT add the App.** Leave the admin team there for emergencies if you
  must, but keeping `<slug>[bot]` out of bypass is the whole point — the bot is then subject
  to every rule even while humans can override.

## Step 3 — link the App to a team

Run this in a terminal on the host, at a team that was started before:

```bash
claudlobby --fleet TEAM connector link github --existing
```

It asks for the App ID and for the path of the `.pem`, and GitHub says the rest. Before it saves anything it shows the
App's name, the repositories that it reaches, those of the team's projects that it doesn't reach, and each permission of
Step 1 that it lacks. On your `yes` it saves the three `GITHUB_APP_*` values in the team's `.env`, and a copy of the key for
your user only. The file that you named stays where it is. Once the App reaches repositories, the command ends with what to
change in `fleet.yaml`, with this App's own name and number (Step 4). No bot uses the App before that.

- **Run it again later.** Enter keeps what is saved. So the same command goes on once an App that was on no account is
  installed, takes a new key, and shows how the App stands now.
- **One App for a team.** When the App is on several accounts, you pick one. A team whose `fleet.yaml` names
  another App is refused. Another team of this installation can have an App of its own.
- **When GitHub doesn't know the App with that key,** nothing is saved. The command gives the fingerprint of the key in your
  file, to compare with those on the App's page, or says by how much this computer's clock is off.

### The older way: `host github-app setup`

Use it before the team's first start, or for a team with [the older settings](#the-older-settings). It also needs the
**Installation ID**: `https://github.com/organizations/<org>/settings/installations` → **Configure** next to the App → the URL
ends in `/installations/<INSTALLATION_ID>`.

Tighten the `.pem` and run the setup command. Its packaged script writes NO git
config and installs nothing on your PATH (the compositor owns per-bot git routing) — it
**validates the credentials end to end through the real mint path**, writes the operator
config file, and prints the exact fleet values to wire.

**On a Mac that has already launched, run `setup` and `token` in a Terminal window at the Mac, not
over SSH or inside tmux.** There the operator check may be unable to verify the caller, and then it
refuses with `operator ancestry could not be verified`.

```bash
# On the host, with the key already copied to e.g. ~/.config/claudlobby/my-app.pem
chmod 600 ~/.config/claudlobby/my-app.pem

claudlobby host github-app setup \
  --app-id 1234567 \
  --installation-id 7654321 \
  --private-key ~/.config/claudlobby/my-app.pem \
  --slug my-fleet-bot
```

On success it prints the fleet-`.env` names, the `fleet.yaml` `github_app:` snippet, and the
bot commit identity. On a 401 it prints a troubleshooting tree (wrong key vs wrong App ID vs
revoked key vs clock skew) with a key-fingerprint recipe.

This command writes nothing for the team. So before Step 4, put the three `GITHUB_APP_*` values that it prints in the team's
`.env` yourself: point 1 of [the older settings](#the-older-settings) shows them.

## Step 4 — wire the fleet

`fleet.yaml` needs these lines. `connector link` ends with what to change in the file as it is, and the older way prints the
App's two facts:

```yaml
fleet:
  defaults:
    connectors:
      - github: {login: app}
    github_app:
      slug: my-fleet-bot
      bot_user_id: 12345678      # the number of the App's bot account, not the App ID
```

**A name can stand only once in one place.** When `defaults:` has `connectors:` already, add the one `github` line to that
list, or put it in place of the list's `github` entry. When it has `github_app:`, correct the two facts there. A second
`connectors:` takes the first one's place without a word, and its connectors are gone. For some of the bots alone, both parts
go under those bots and neither under `defaults:`, since `github_app:` there also gives the App to a bot that names no login.

The `gh` and `git` of the team's bots then sign in as the App and as nobody else, unless a bot's own line names another
login or a command brings a token itself: [The GitHub login of a bot](../fleet-yaml-schema.md#the-github-login-of-a-bot).
[An update writes such a line](../fleet-update-lifecycle.md#the-github-login-of-each-bot) into the bots' own lists. So where a
bot has one, change that one: `connector link` names each. A `gh` that you signed in on this computer stays there, and a
program that goes around the bots' own `gh` and `git` can use it. Apply it with `claudlobby config apply` from an operator
shell. A running bot has it from its next restart.

### The older settings

`github_app:` without a `github` line that names a login. `git` and `gh` then follow rules of their own, which the next section
describes.

1. **Fleet `.env`** (`local/<fleet>/.env`) — names are the contract, values stay out of git:

   ```
   GITHUB_APP_ID=1234567
   GITHUB_APP_INSTALLATION_ID=7654321
   GITHUB_APP_PRIVATE_KEY_PATH=/home/you/.config/claudlobby/my-app.pem
   ```

2. **`fleet.yaml`** — git auth routing and the commit identity:

   ```yaml
   fleet:
     defaults:
       github_app:
         slug: my-fleet-bot
         bot_user_id: 12345678      # the App's BOT USER id, printed by the setup script
         # orgs: [MyOrg]            # scope the bot identity per org — see "Choosing the identity" below
   ```

3. **MCP** — the App-token GitHub server: add `github-app` to a bot's `connectors:` list
   (`connectors: [github-app]`). See [`../../library/connectors/github-app/guide.md`](../../library/connectors/github-app/guide.md).

4. Apply the change with `claudlobby config apply` from an operator shell, using the stable installation CLI, and inspect it with `host update status` ([Managed Git delivery](../fleet-update-lifecycle.md#managed-git-delivery)). The composed `.gitconfig`,
   `bot.conf`, and the `tools/gh` wrapper reach a running bot only at its next restart.

## Choosing the identity: App, operator, or both

For a bot with [the older settings](#the-older-settings), `github_app:` is the whole switch, and `orgs:` decides **where** the App identity applies.
Three shapes, from the schema reference
([`fleet-yaml-schema.md`](../fleet-yaml-schema.md#fleetdefaultsgithub_app--botsnamegithub_app)):

- **Operator only — the default.** No `github_app:` block. The bot commits and pushes as the
  operator (the existing `git_credentials` / PAT path). App-auth is dormant: declaring nothing
  composes nothing.
- **App everywhere.** `github_app:` with `slug` + `bot_user_id` and **no** `orgs:`. Every
  github.com repo the bot touches commits under the bot's name with the App's email, which
  GitHub shows as `<slug>[bot]`, and authenticates via the App. Use
  this only when the fleet works solely in orgs the App is installed on — a helper failure has
  nowhere to silently fall back to, which is the point.
- **App on some orgs, operator on the rest — the mixed case.** `github_app:` with
  `orgs: [AppOrg]`. For `git`, repos whose **remote** is `github.com/AppOrg/*` commit with the
  App's email via the App; **every other repo keeps the operator identity.** This is
  the important one: a fleet can commit to the App's org as the bot and to *your company's* org
  as you, and **the App needs zero permissions on the company org** for those pushes, which
  route through the host's default git helper. `orgs:` scopes `git` only: the bot's `gh` runs
  as the App in every repo unless `GH_TOKEN` or `GITHUB_TOKEN` is set, so `gh pr create` on a
  company repo acts as the App, and fails where the App is not installed. To give `gh` and `git` the
  same login for each owner, name it in the bot's `github` line instead of `orgs:`
  ([The GitHub login of a bot](../fleet-yaml-schema.md#the-github-login-of-a-bot)).

Worked example — a fleet that works in both `AcmeBot`'s repos (as the bot) and your company
`AcmeCorp`'s repos (as you):

```yaml
fleet:
  defaults:
    github_app:
      slug: acme-bot
      bot_user_id: 12345678
      orgs: [AcmeBot]          # bot identity ONLY on AcmeBot repos
```

A commit in an `AcmeBot/*` checkout carries the bot's name and the email of `acme-bot[bot]`; a
commit in an `AcmeCorp/*` checkout is authored by the operator (your `.env` PAT / host `gh`). Register the App on
`AcmeBot` only — `AcmeCorp` grants it nothing. Matching is on the repo's remote URL (all three
spellings: `https`, `git@github.com:`, `ssh://`) and is **case-sensitive** on the org segment,
so a non-canonically-cased clone (`acmebot` for `AcmeBot`) falls back to the operator.

### Altitude — one App for a whole fleet, or per bot

`github_app:` sits at two altitudes and merges **per field**:

- **`fleet.defaults.github_app`** — disseminates to every bot in the fleet. The usual case:
  one App identity fleet-wide.
- **`bots.<name>.github_app`** — overrides or adds fields for one bot (e.g. a narrower `orgs:`).
- **`github_app: { enabled: false }`** on a bot — opts that bot out of a fleet-wide App default,
  back to the operator identity.

The credential **values** (`GITHUB_APP_*`, Step 4) live in the fleet `.env`. They *can* sit at
the host tier (`~/.env`) so several fleets on one box reuse one App's key. Nothing stores an
App token, so a fleet or a bot with all three of its own App values gets only its own App's
tokens. Set all three: a value missing from a bot's environment is read from the host's config
file, which holds whichever App `host github-app setup` last wrote. Not so for a bot whose `github` line names its login: there
the missing value is named, and what needs the App stops. The daily credential check reads the host,
root and fleet tiers, not a bot's own values. There is **no single host-level `github_app:`** that flips every fleet on — each
`fleet.yaml` declares its own.

## Step 5 — verify (the proofs that matter)

Do Step 2 first, then ask the App bot to run these in its own session. `git` and `gh` there
resolve the App identity automatically (the composed gitconfig routes credentials through the
App helper; the `tools/gh` wrapper mints per call when neither `GH_TOKEN` nor `GITHUB_TOKEN`
is set). Do not run them in your own shell: there `git` and `gh` use your login. A bot that
follows the `no-push-main` or `no-merge-own-pr` guardrail declines #3 or #4. That refusal does
not test the ruleset, so check the ruleset in the repo's settings instead.

```bash
# With `orgs:`, use repos in those orgs for every check below.
# 1. The bot can push a branch to a repo the App is installed on.
#    (in a checkout under the bot's projects/, on a NON-protected branch)
git commit --allow-empty -m "app-auth smoke test"
git push origin HEAD:app-auth-smoke      # succeeds silently — helper minted a ghs_ token

# 2. Scoping: a repo NOT in the App's installation is refused.
git ls-remote https://github.com/<org>/<repo-the-app-cannot-see>.git   # 404 / auth failure

# 3. Branch protection blocks the bot from main — even for an admin operator.
git push origin HEAD:main
# Expected: GH013: Repository rule violations found — Cannot push to this protected branch

# 4. The bot cannot merge its own unreviewed PR.
gh pr create --fill --head app-auth-smoke --base main
gh pr merge --squash <PR#>
# Expected: refused — the PR is not mergeable (lacks a required approval from a non-author)
```

Then confirm on github.com that the smoke commit shows the **`my-fleet-bot[bot]`** avatar and
account, not your personal one; `git log -1` shows the bot's own name beside the App's email. `claudlobby --fleet <fleet> host credentials reconcile`
reports declared and resolved App credentials; the hourly key check (or an operator's
`host credentials check`) tests the App's key: it signs with it, asks GitHub for an
installation token and reads the installation's repositories (`works`).

## The `gh` CLI

The fork this ported from **banned `gh` on the box** because gh's own credential helper (via
the OS keychain) would shadow the App helper. Claudlobby does **not** need that ban: the
composed per-bot `.gitconfig` resets the credential-helper list inside bot contexts, and the
composed `tools/gh` wrapper (on the bot's PATH ahead of system `gh`) mints an App token per call.
So `gh` works normally on an App bot and runs as the App identity.

In your own shell, mint per call and never export at boot — the token dies in about an hour.
The `&&` stops the line when no token comes back, so `gh` never runs under another login:

```bash
token=$(claudlobby host github-app token) && GH_TOKEN=$token gh pr list
```

`host github-app setup` and `token` use the same operator check as the other owner commands:
they are for an operator's own shell, not for a bot or a scheduled job, including your own
cron. A scheduled job has no supported way to get an App token. Give that work to an App bot
instead: `gh` in its session already runs as the App.

## Rotation and revocation

This is for the App's private key. For any other key, see [Replace a key](replace-a-key.md).

The App private key never expires, so rotate it deliberately (annually, or after any suspected
leak). GitHub supports **overlapping keys**, so there is no downtime:

1. Generate a NEW private key in App settings (both are now valid).
2. Copy it to the host and run `claudlobby --fleet FLEET connector keys set GITHUB_APP_PRIVATE_KEY_PATH
   --file NEW.pem`. It tests the key with GitHub, saves a copy for the bots on your `yes`, and offers
   the restarts. Do this for each fleet that uses the App.
3. If you used [the older way](#the-older-way-host-github-app-setup) in Step 3, run it again, with the path of the copy, which
   the command names once it is saved, as `--private-key`: so the setup config file names the new key too.
4. **Delete the OLD key** in App settings once every reason to keep it in the command's last lines is done
   ([how to read them](replace-a-key.md#5-read-whether-the-old-key-can-go)). Then delete the old files.

To revoke access entirely, uninstall the App from the org (immediate) or delete the App.

## Common issues

- **`gh` or `git` of a bot says that it "has no value for GITHUB_APP_…"** — the team's `.env` lacks that value. Run
  `connector link github --existing` (Step 3), then restart the bot.
- **`host github-app setup` 401 "A JSON web token could not be decoded"** — the `.pem` belongs
  to a different App than `--app-id`, `--app-id` is wrong (Client ID or Installation ID
  supplied instead), the key was revoked, or the clock is skewed. The script prints the full
  tree with a fingerprint-compare recipe.
- **Commits attributed to you, not `<slug>[bot]`** — `github_app.slug` and `bot_user_id` must
  BOTH be set for the composed identity to arm; the validator warns when only one is. Confirm
  the bot restarted after the update was applied.
- **The key check reports the App's key as `lacks_permission`** — the installation reaches no
  repository. Check the App's repository permissions (Step 1).
- **The bot can push to `main`** — the ruleset added the App to the bypass list, or targets
  the wrong branch. Re-check Step 2.

## File reference

| File | Role |
|---|---|
| `claudlobby --fleet TEAM connector link github` | has GitHub make an App for a team, in a browser on the host, and saves the same three values and the key |
| `claudlobby --fleet TEAM connector link github --existing` | gives a team an App that exists: asks GitHub about it, saves its three values and a copy of its key, and says the `fleet.yaml` lines |
| `claudlobby host github-app setup` | one-time validation + config write + prints fleet values via packaged native script |
| `claudlobby/_runtime_scripts/git-credential-github-app` | the git credential helper (mints the token) |
| `claudlobby host github-app token` | prints a token for deliberate per-call `gh` use via the private mint helper |
| `claudlobby/_runtime_scripts/github-app-mcp-wrapper.py` | keeps the GitHub MCP server on a fresh token; a failed App login waits and never starts it as `GITHUB_PAT` (fix the key, then restart the bot) |
| `library/connectors/github-app/connector.yaml` | the `github-app` connector's server |
| `library/connectors/github-app/guide.md` | App-mode integration guidance |
| `documentation/examples/prevent-main-push-ruleset.json` | the branch-protection ruleset |
