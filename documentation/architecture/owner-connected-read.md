# Connected read sessions

Core's opt-in connected read backend lets the website's workspace app read an
approved host directly with an opaque credential held in browser memory. It does
not proxy private data through the website or grant fleet actions. The website owns
the client and every screen; this page says what the host answers and what the
[browser side must do](#what-the-browser-side-must-do). Actual device/Serve/browser
acceptance remains a separate gate. These sessions are the only way to read a
computer's records from a browser.

The host requires an existing native paired owner, effective active local
workspace binding, matching canonical recorder source and fixed HTTPS issuer/
operational Origin configuration. Explicitly prepare optional session storage:

```
claudlobby --root DATA_ROOT host owner initialize-connected
```

Replace DATA_ROOT with the intended existing installation. The interactive
preview describes only optional connected-session tables in the existing owner
authority database; approval issues no binding, session or action grant. Optional
workspace authority must already be initialized. Normal requests/status never
create, migrate or repair either schema. Partial/unsupported schemas refuse.
Existing `host owner serve --workspace-issuer ... --workspace-origin ...` selects
the exact issuer and operational Origin; no CORS origin comes from client JSON.
Serve's contained Unix socket and freshly verified native principal remain
required; bearer possession alone is insufficient.

## Finite credential protocol

Under `/api/owner/connected/`:

| Door | Input | Success |
| --- | --- | --- |
| POST challenge | JSON `{}` or `{"session":"lent"}` ([below](#a-session-for-a-connection-over-the-websites-page)), no credential | 202 awaiting_session_assertion, version1, nonce, issuer, host_uid, operational_origin, binding_revision/generation, expires_at |
| POST issue | exactly `{nonce,assertion}`, no credential | 200 ready plus token |
| GET status | one Authorization: Bearer token | 200 ready without token |
| POST renew | bearer and JSON `{}` | 200 ready plus replacement token, old token invalid; 403 once the session is 30 days past its sign-in (a lent one: 11 h 45 min) |
| POST logout | bearer and JSON `{}` | 200 version1 signed_out |
| GET/HEAD read/<suffix> | bearer, canonical queries | unchanged canonical read envelope or SSE |

All POSTs require JSON and X-Claudlobby-Owner:1; all doors require exact Host and
operational Origin, no Cookie, no credential URLs or redirects. Finite OPTIONS
checks current native owner/source/binding, requested method and exact header
set. Boundary-valid responses allow only that Origin, no Allow-Credentials or
Set-Cookie. All responses are private/no-store/no-referrer/nosniff; wrong boundary
has no CORS. Fixed400 invalid_request,403 denied,405 finite Allow,503 unavailable
retain refusal versus unknown semantics. Exception/native/JWKS output is never
returned. Bounded body/deadline/work ownership is shared with the bootstrap
handler; issue35seconds, other lifecycle/preflight15seconds, eight outstanding
workers. Cancellation retains started synchronous work until drained; queued
expired work cannot create authority. Shutdown stops admission and drains owned
work and read streams.

The fresh session assertion is NOT the enrollment assertion. Exactly14 claims:
iss,sub,workspace_id,host_uid,nonce,operational_origin,binding_revision,
binding_generation,aud,purpose,iat,nbf,exp,jti. Purpose is
`claudfather-workspace-host-session-v1`, audience
`urn:claudfather:host:<host_uid>:workspace-read-session:v1`. Maintained EdDSA
verification uses the fixed issuer's bounded public JWKS; iat==nbf, lifetime<=120
seconds. Website subject/workspace must exactly match the current locally
approved binding. JWT/key/profile shape alone is not host authority. Enrollment,
document-ticket and ordinary-user purposes fail. No assertion is persisted.

A120second host challenge retains nonce digest and complete immutable owner/
binding snapshot. Atomic issue consumes it once and stores a900second session's
SHA256 digest plus that snapshot. Token is32 random bytes/canonical43char
base64url, returned only on successful issue/renew, never persisted cleartext.
At most 32 challenges wait; when all are taken, a new one replaces the oldest.
Sessions cap at 32. Stale and expired connected rows can be cleaned at issuance. A connected read
session grants no fleet action by itself; separate action doors require the
existing explicit local grants.

Ready JSON contains version1,state:ready,relative expires_in, exact existing
read_profile `{version:1,profile:"direct-owner-read-v1",host_uid}` and
session_context with exactly issuer,subject,workspace_id,binding_revision,
binding_generation,operational_origin. The profile names the canonical
direct-to-host read protocol, not cookie authentication. Holding a profile is not
authentication.

## A session for a connection over the website's page

A device that isn't on Tailscale can reach a computer over the website's page. That
connection gets a session of its own kind, a lent one. It can read what the app shows and
send where the person allowed it, and it is over 12 hours after its sign-in.

- **Asking:** the app sends `{"session":"lent"}` with the challenge and gets the usual answer
  plus `"session":"lent"`. A version that doesn't know the kind answers 400 `invalid_request`
  to a linked owner. An app that gets that answer says that the computer needs an update; it
  never asks for an ordinary session over this connection instead.
- **The statement:** the 14 claims above plus `endpoint_origin`, the address the website has
  saved for this computer. Its purpose is `claudfather-workspace-host-lent-session-v1`. The
  host accepts it only when `endpoint_origin` is exactly its own configured address:
  lower case, and a port only when it isn't 443. The challenge and the statement have to name
  the same kind: a session is always of the kind that was asked for. The website can't widen
  what the session may do: the lists are the host's.
- **Reads:** overview, fleets, waiting, keys, connectors, jobs, finished, presence, tasks, tasks/wi_ID,
  channel, inventory, org and equipment.
- **Actions:** context, send and receipt, for a message and for an answer to a bot's question,
  each under the person's own permission for that team.
- **Everything else answers 403,** setup and Claude's sign-in included. A door added later is
  closed to such a session until it is opened to one by name.
- **Its end:** renewal keeps the kind and stops 15 minutes before the 12 hours are over, so the
  last token ends with them, by the computer's clock. The answers to issue, status and renew carry `"session":"lent"`.
- **Stored** in the same tables, the challenge and the session each under `lent:` and its
  digest. An older version finds neither there and refuses.

## Canonical reads and loss

The read prefix maps once onto the SAME canonical view instance and sampler:
summary,overview,fleets,channel,tasks,exact tasks/wi_ID,waiting,keys,connectors,jobs,finished,identities,inventory,org,
utilization,equipment,search,grid,presence,trust,stream. No action, root, asset or
arbitrary added route is exposed. Canonical query/window/ownership/source
snapshot contracts remain authoritative, including detail beyond the board cap.
Duplicate/unknown query keys refuse. GET/HEAD remain reads only.
A `limit`, or `stream`'s `cursor` or `once`, that is empty or not a whole number,
or `equipment` without `alias`, answers 422 with only `detail` and no `state`.

Native principal verification and exact current owner, token time, binding
revision/generation/full snapshot and host UID admission bracket private bodies.
Connected SSE refreshes native proof before EVERY event/comment chunk. Current
owner/binding revocation or principal loss prevents subsequent delivery. The
canonical same-snapshot data contract remains unchanged: source ownership in
queries is admitted inside that snapshot; closing admission checks current
host-UID file/session/binding, not a fresh ledger-marker query for every byte.

SSE preserves canonical Last-Event-ID > cursor query > HEAD precedence, source-
local numeric cursors, named source frames, retry and ping comments. Credentials
are header-only, so a client reads the stream with `fetch`: `EventSource` cannot set
the header. The separate grant-bound action doors are described below.
Finite reads and first stream headers have15second bounds; healthy admitted
streams have no idle timeout. Held denial prevents headers/private data; a
denied started stream ends, while other partial responses remain incomplete.

Renewal is host-local under a valid session, current native owner and current
binding, for 30 days from the sign-in. After that the host refuses it, and the
session runs to its own end; a fresh sign-in starts another 30 days. A refused
renewal therefore says nothing about the person. A refused challenge does. A refused
issue can also mean that its challenge is no longer held, which a fresh sign-in
settles. Renewal is not a recurring website lease. Fresh issuance always needs fresh
account evidence; a retained enrollment JWT or claimed identity cannot recover
an expired session. Source preflight refusal retains the old renewal token;
loss after rotation is unknown. Lost issue/renew/logout replies are not no-effect
proof and offer no plaintext-token recovery. A lost issue, renew or logout reply
is never replayed; a fresh sign-in (a new challenge and statement) is the way back.
After a lost renew, a refusal of the old token means that fresh sign-in is needed
(likewise after a read-only refresh whose replacing issue got no answer). Abandoned sessions expire within their bounded lifetime.
Logout affects only its connected session, not pairing,
binding, other sessions or grants.

Remote account/membership/reference removal is not instantly known to an offline
host: enforcement is pending until applied locally or observed by the browser.
An existing approved session can renew within its 30 days during provider outage
while the local binding remains current. Observed account/workspace change must close streams,
abort reads, erase memory credential/private display and fence late results.
A stolen token from another native principal fails; another device of the SAME
native owner could use it. Memory is not XSS protection or device key binding.
Operational release/CSP/literal rendering and actual device proof remain gates.

Connected HEAD reads execute the same canonical GET query and protected source/
response admission as GET, retaining status/headers while suppressing all body
bytes. Stream HEAD stops the canonical producer after its first admitted chunk, without
rewriting query parameters or leaving an idle SSE reader alive. The explicit connected route/query allowlist remains
a deliberate ceiling; focused contract checks detect drift in its selected
canonical query parameters without automatically exposing new routes.

## What the browser side must do

The website owns the client. The host's rules hold only if the client keeps these:

- **Credential.** Send the token only in the `Authorization` header, with no cookies,
  no caching and redirects treated as errors. Never store, log or return the token,
  the nonce or the statement, and never put one in a URL. A reload needs a fresh
  sign-in.
- **Who and where.** Before using a session, compare the account, workspace, binding
  and operational Origin in the answer with the expected ones. Take the host UID only
  from the exact-origin challenge and pin it: another host needs a new connection.
- **Refuse, don't guess.** A missing, malformed or unsupported profile, body or stream
  frame is no answer. It is never an empty one.
- **Never repeat a change.** An issue, renew, logout or action whose answer was lost is
  unknown. Look an action up by its original request ID; never send it again.
- **Let go.** When the session ends, or the account, workspace or saved computer
  changes, stop reads, close streams, forget the credential, clear private text and
  ignore late answers. Signing out ends only that session, not the pairing or binding.
- **Stream.** Keep the numeric cursor of each computer, and honour the named `source`
  event, `retry` and comments. Use one reconnect budget, which a successful ordinary
  read does not refill.
- **Many computers.** Keep each computer's rows, cursor and freshness apart, and name
  the computer on each. One that cannot be read never hides another, and partial totals
  say what they cover.

The host doesn't learn of a website sign-out or a removed computer by itself. A session
it still admits can renew within its 30 days during an outage of the website while
the local binding stands, so the client must end it when it sees the change.

**What a connection may send.** Messages, and answers to bots' questions, each with a grant
of its own that the person has approved on that computer (`action-context`, `action-send`,
`action-receipt`). Over the SSH carrier only these two are carried; the HTTPS connection also
carries nudges and task feedback when the person has approved them. Instruction edits and permission answers
are refused on these connections even with a grant. Both stay on the computer's
own command line; a permission can also be answered through a computer run the
person confirms ([front-end contract](front-end-contract.md)).

## A started computer's parts

A `ready` session on a started computer offers the ordinary reads as before and
one more read that needs no setup approval: the **parts read**, `POST
/api/owner/connected/setup/state` with body `{}` (`setup-state`, input `{}`, on the
SSH route). It is admitted by the
connected session alone, checked before and after, and it writes nothing. It
answers

`{"version":1,"revision":<installed source revision>,"computer":"started"|"not_started","provider":{"state":"not_linked"|"linked"|"signed_out"|"unknown","link":"available"|"not_here"},"team":{"state":"none","start":{"state":"none"},"choices":2,"requests_waiting":<count>|null,"projects_change":null},"teams":<count>|null,"bots":[],"helper":{"state":"asleep"|"later"}}`

`revision` is the installed source revision, so a view can tell when the
computer is behind the website. `computer` is `started` for a computer started with
no team, or one a team start added its first team to (`start_state`'s `started`
and `team_added`), or one whose committed configuration lists a team. `teams`
counts those teams: 0 where no configuration was committed yet, and null where
one is there and cannot be read, so `not_started` beside that null means "can't
tell". It is a count, not a running state: it is also true mid-Launch, after a failed
Launch and after a stop, so a screen never says "running" from it.
`provider` is `linked`, or `signed_out` as below, exactly when a Claude sign-in line with a value is saved
in this computer's `.env` (`environment_linked`), under the same file checks every
sign-in attempt already makes (`environment_ready`, unchanged); the line's value
is never read out, and no approval and no attempt's record decides it. It is
`unknown` when there is a `.env` and the check cannot read it: one that is not a
single-link regular file of this user with mode 0600 and at most 64 KiB, that
changes while read, or that has a line before the sign-in line the check cannot
read. It is `signed_out`, with `signed_out_since` beside it (UTC, or null when the
time can't be read), when a sign-in is saved and Claude refused a session that started after
that `.env` was last saved, whatever restarted since, and no bot on it has made a tool call after that in the session it is running now. A stopped bot counts. The time is null too when that first refusal was of the sign-in
saved before this one. A bot doesn't count when it signs in from elsewhere: any sign-in line in its own or its fleet's
`.env`, an empty one too, an Anthropic API key in any file it starts from, or a file of its own that can't be read, a link included. A
bot that was starting while the new one was saved may be counted wrongly, and a fleet folder that can't be opened hides
every refusal; a bot's hides only its own. Otherwise `signed_out_since` is left out. It comes from the same record as
`presence`'s `signed_out`. `can_replace: true` is there
only while nothing on this list would refuse a link run asked to replace the saved sign-in: `link`
is `available`, `.env` has a sign-in line and every line of it can be read, no sign-in is under way,
and no update holds the computer. The run checks more before its card, such as Claude's own program. A screen offers a new sign-in in place of the saved one
only then; the run checks everything again. For `unknown`, a screen says it can't tell, and never offers a first sign-in as if none were
saved. These read as `not_linked`: no `.env`; an empty value
(`CLAUDE_CODE_OAUTH_TOKEN=`, `''` or `""`); and an API key or Claude's own
`claude login` files, which are not this line. `provider.link` says whether
this computer takes a link approval (below): `available` on a Linux computer
that `start_state` reads as `started` or `team_added` and where no team approval or Launch is
retained, `not_here` on every other computer (one today's nine-card guide set
up, one not started, a Mac, or one whose team tables cannot be read). It depends
on no approval and no attempt, so it reads the same for a computer read after
read; a view that finds no `link` key is talking to an older core. Every other
byte of the answer is as it was before the key existed. `provider.signin` is
present only while the computer holds a link approval (below) that was made
under its active connection and has not
lapsed unused, and Claude is not linked; once linked it is left out, unless the
approval replaces the saved sign-in (its record says `replaces`). It is
`{"generation","phase":"approved"|"waiting"|"ended","attempt_id","state","reason","code_sent","retryable","unconfirmed"}`:
`approved` before the approval's first attempt (the attempt fields `null`,
the flags false), `waiting` while its current attempt is starting or waiting
with the sign-in lease held, else `ended`. `state` and `reason` are that
attempt's, except that a starting or waiting attempt whose lease is free reads
`unknown`/`interrupted`, as the status call reads it. `code_sent` says a code
was delivered; `retryable` that a begin would now admit a new attempt under
the same approval; `unconfirmed` that the attempt ended
`unknown`/`child_quiet_unproven` and its lease is still held. It never holds a
url, a code or a token: the url stays in the status call. A view resumes from
this key alone. `team.state` is
`launch_unfinished` while a team preparation that a Launch dispatched has not
finished cleanly (its update record is not `done`, or is `done` with health
errors), and when the update record cannot be read. Otherwise it is `approved`
when the retained team approval is valid now (`allowed`: not withdrawn, expired,
not yet valid or bound to a changed setup), and the committed configuration was
read and does not list that approval's team: the setup guide
holds an approval that nothing it set up runs from, so a view continues with the
guide (`provider.link` is `not_here` there, and Connect would not get anywhere).
A `teams` of 0 alone never says this, because an absent configuration also
reads 0; nor does a computer whose team tables cannot be
read. Otherwise it is `none`: so a computer with no committed configuration yet
reads `none` even with a valid approval, and so does an approval that is no
longer valid. A view that never sees `approved` is talking to an older core.
A team start's update is a team preparation too, so `team.state` reads
`launch_unfinished` while one is unfinished after its dispatch, and the starter
team read is null then. `team.start` says where a team start on this computer
stands ([first-team setup](../first-team-setup.md#a-first-team-on-a-started-computer)):
`none`, with a `line` when the last start was cut off before it was handed to the
updater (nothing of it runs, and the next start clears it); `planning` while a
plan is being made; `planned` while an unexpired plan is kept and nothing started;
`launching` while a start is prepared, and from dispatch until the team runs and
its finish settles; `goal_unsent` when the team runs and no finish is running or
settled (the computer run's team intent with no goal sends it:
[first-team setup](../first-team-setup.md#the-computer-runs-team-intent));
`unfinished`, the same for a start with no goal (the same intent finishes it, and
nothing is sent; both also after a later update);
`failed` with `request_id`, core's `line` and `bots`: an update that stopped, or whose job
is seen to be gone (killed, or the computer restarted), which goes on by that
request; or a cleared start whose changed team file was kept, with `kept_file`
naming where, which a team run with `again` passes over. `bots` lists the bots this start recorded as
not brought up, `{"name", "why"}` each. It is empty when there is none on record, also when only something
other than a bot is down. `why` is `waits_at_a_question` (its window shows a question that Claude asks before
its first use), `signed_out` (Claude refused its sign-in, and no other was saved since), `not_started` (it did
not come up, or did not report in time) or `other`; `running` once the finish settled, with its `goal`
(`state` and `reason` only; `state` is `none` for a start with no goal), `live`
(`up`, `down`, `sampling` or `unknown`) and `down`, the names of the team's bots
that were found down, or null when nobody can say; and
`unknown` when it cannot be read. A start cleared before dispatch reads as nothing
started. A view that finds no `start` key is talking to an older core. `helper` is
`asleep` until Claude is linked, then `later`. Later versions add keys and states
inside a part and entries in `bots`; `version` stays 1 while nothing is removed
or renamed. `team.requests_waiting` counts the team requests waiting for an
answer (at most 99, `null` when unknown). `team.projects_change` is `null`, or
`{"state","request_id"}` for a project edit (`changing`, `done`, `failed`,
`refused`, or `unknown` with no request ID). Two more reads are admitted by the
connected session alone, `setup/requests` and `setup/projects` (see the
[front-end contract](front-end-contract.md#setup-operations)).

A renewal of the same session changes nothing in this answer. A refusal, a lost answer,
an answer a client cannot use, or a computer whose core has no parts read says nothing
about the computer: keep the last good answer for that connection and say how old it is.

## The starter team, before Claude

Before anything is launched, and before anyone signs in to Claude, the computer can
describe the team the website's guide will start: a lead, an engineer and a reviewer
under "You", each with one plain line, what it is equipped with and its full
instructions. Two reads carry it.
Both are admitted by a connected session alone (a `setup_only` session too), like
the parts read, are exempt from the generation check, take exact bodies, answer
within the default 15 s on the computer, and write nothing: no folder, file,
temporary project or cache.

- **`POST /api/owner/connected/setup/team`**, body `{}` (`setup-team`). It
  answers `{"version":1,"team":null}` whenever anything is configured, launching
  or launched: the committed configuration lists a team or exists and cannot be
  read (an absent one is the fresh state, which shows the team); a team
  preparation a Launch dispatched has not finished cleanly, or its update record
  cannot be read (`launch_unfinished`, the parts read's own rule); or the team
  setup's tables hold a Launch reservation or a prepared request, or cannot be
  read. An approved, unlaunched approval still shows it. Otherwise `team` is
  `{"state":"not_started","template":"project-team","revision":…,"owner":"You","can":[…],"asks_first":[…],"members":[…]}`.
  Each member has `id`, `title`, `line`, `reports_to`, `model` in words,
  `shown` (at most 8 parts, each `{"group":"knows"|"can"|"rules","name","line"}`)
  and `routines`, the count of its other parts. `revision` is the installed
  source revision and the SHA-256 of the composed configuration, so a view can
  tell whether text it already holds is current. It stays inside the 128 KiB
  setup bound.
- **`POST /api/owner/connected/setup/instructions`**, body `{"bot":<id>}` with
  the id matching `^[a-z][a-z0-9-]{0,39}$` (`setup-instructions`). It answers
  `{"version":1,"bot":…,"revision":…,"text":…}`, the bot's composed `CLAUDE.md`
  as this computer would compose it today, with no goal in its mission,
  and the owner's home folder written as `~`, so the
  account name is never sent. It is refused (403) where the team read says
  `null` or the bot is not a starter member. An answer whose serialized body would
  pass 256 KiB says `"too_long":true` instead of carrying the text. Composing is
  serialised, one at a time, for both reads. Every hop admits this one answer up to 512 KiB with
  a 45 s wait; every other setup answer keeps 128 KiB.

Both build the fleet from the installed `project-team` template as the computer
run's team start does: fleet `web-app`, a new project under
`~/claudfather-projects` and the fixed local Claude profile, which need not exist
yet. Neither reads an approval. The
words come from core's own table (`claudlobby/plane/team_words.py`): each
team-level line names the template rule it rests on and is shown only while
that rule holds, and its tests fail when the starter template changes without
it. "Asks first" is an instruction to the bots, set per project, not a block, and a
screen must not call it one.

## A link approval for Claude sign-ins

A started computer from the newer setup has no team approval and no team tables
(`setup_metadata`, `setup_grant`, `setup_previews`). A **link approval** is one
yes, on such a computer, to Claude sign-ins for a short time. Core records it
only after a yes on the computer run's `link_provider` card, asked only with that
run's link intent (`link_claude: true`, see the
[website boundary](website-boundary.md#the-computer-runs-link-intent)); nothing
a person sees changes until the website sends that intent.

**The record.** One row in its own table, `setup_link(singleton, snapshot)`,
never a `setup_grant` row: any team row makes the computer read as set up to the
computer run, and a core without this record reads only the three team tables,
so to it the computer still has no team setup. The snapshot holds exactly
`generation` (a UUID string the writer makes), `binding_snapshot` (the active
workspace binding, read before the card and unchanged inside the write), `installation` and `source_revision`
(the active ones), `provider_signin` (the sign-in scope, as a team approval
carries it), `created_at`, `unused_until` (`created_at` + 900) and `expires_at`
(`created_at` + 1500). A row with any other key set, a non-UUID generation,
other offsets, a time that is not a finite number or a scope of another shape
does not read (two keys are there only when true: `replaces`, for a new sign-in in
place of the saved one, and `over_run`, for
[a sign-in over the run itself](website-boundary.md#a-sign-in-over-the-run-itself),
which every door here refuses), and every door refuses it as unavailable. The approval is
**spent** once an attempt row has its generation: that row is inserted in
begin's own transaction, so a refused begin spends nothing, and nothing in the
record changes, so every later admission of the same approval still matches.

**The writer** runs in one write transaction and writes nothing when it refuses.
In order: the owner's grant and the active binding, which must be the ones that
stood when the card was shown (`setup_denied`, final for the run: a new run shows
a fresh card); the
installation and active revision (`setup_source_changed`); a retained team
approval or Launch, by the computer run's own test (`use_full_guide`);
`start_state` is `started` or `team_added` (`not_started`); the sign-in lease is free
(`signin_live`, or `signin_unconfirmed` when the lease is held over an attempt
that has ended). A worker in another process closes its lease a few
milliseconds after its last row, so a lease held over an ended attempt other
than `unknown`/`child_quiet_unproven` is probed again, up to 50 times 0.01
seconds apart, and reads as free once released; the computer run's own check
before its card and begin decide the same way. The writer waits inside its
write transaction and begin inside its lock and write transaction, so no new
attempt can be committed meanwhile (the computer run reads the attempt again
after waiting); the wait is at most half a second, about two seconds under
begin's lock at worst, and cannot deadlock, because a worker closes its lease
outside that lock with no database write. A `starting` or `waiting` attempt
with the lease free has ended (its worker is gone) and is left as it is. A new
yes replaces the row.

**The doors.** The four sign-in calls (`setup-signin-begin`, `-status`,
`-code`, `-cancel`) keep their names and keys. On a computer that holds no link
approval they are exactly today's team calls, in today's order: the team
approval is admitted first, then the payload, so every answer is as before. On a
computer that holds one, their door checks the headers, the principal, the
connected session alone, the binding's issuer and origin, and the payload, then
reads which approval the payload's `generation` names: with none of the team
tables, the link approval; with some but not all, unavailable; with all three,
the team approval when it is active and names that generation, and otherwise
the link approval. The engine call follows (begin's own checks are below),
then the principal again and the same approval's own admission with the
approval it read. A link approval is admitted with the team approval's fences:
the connected session, the row, the same binding, its time window, the exact
approval, and no team approval or Launch retained; then the update fence
(`managed_setup`), maintenance and the provider's pinned binary, as a team
sign-in has. Admission reads only the database, never `start_state`: the
worker re-admits about every 0.1 seconds. `setup-preview`, `-launch`,
`-receipt` and `-context` never read a link approval, so they refuse its
generation.

**Begin under a link approval.** The same attempt ID again returns its status,
as today. A new attempt, inside begin's write transaction and in this order:
the approval is read again and must be the one admitted (a yes that landed
since replaced it: `setup_denied`); while no attempt has its generation,
`unused_until` must not have passed (`setup_denied`, as an expired approval);
`start_state` is `started` or `team_added` (`not_started`; the writer and this are
the only places a link sign-in reads it); then the current attempt. A current attempt
that has ended while the sign-in lease is still held (after the same probes
again as the writer's), or this process's own
attempt that ended `unknown`/`child_quiet_unproven`, refuses
`signin_unconfirmed`. Another approval's attempt that has not ended refuses
`signin_live`; ended means a terminal row, or a starting or waiting row whose
lease is free and whose worker is not this process's. Under the same approval
today's retry rule holds (a retryable ending with no code sent, the attempt
settled), and its cap counts only that approval's attempts (10); a new approval
starts a new count, and the team approval still counts every attempt on the
computer. Then today's window, scope and environment checks, and the lease. A
link attempt that the service's own stop cancels ends `cancelled` with the
reason `service_stopped`, not `effect_uncertain`; a team attempt still ends
`effect_uncertain`.

**The sign-in lease.** `state/provider-signin.lock`, one private file per
computer (a regular file of this user, one link, mode 0600), never removed.
Only a link sign-in takes it: begin, on the path that inserts a new attempt,
inside its write transaction just before the insert, with non-blocking tries
only; a refused or rolled-back begin releases it at once. The worker closes it
after its last write and outside its lock; a worker whose child's reap is
unproven keeps it until its own process exits. Workers run in the process that
began them: the lasting service, or the process of an `owner-signin-v1`
conversation over the SSH carrier. Any process can probe it
without blocking: held means a sign-in may be live; a file that is absent or
unlocked is free (the system releases a dead holder's lock); anything else (a
link, another owner, another name, another mode) refuses as unavailable, never
as free. A team sign-in takes no lease and is unchanged; the two cannot be live
together, because the writer and the link admission refuse a retained team
approval and begin refuses a current attempt of another approval.

## First-use workspace approval

The website asks for the approval through the existing workspace challenge, its host
statement and the host's stage protocol ([owner workspace](owner-workspace.md)). None of
these confirms a binding, initializes the host, grants an action or connects. A screen
shows the staged request's eight digits only for that computer, beside the workspace,
issuer and hostname they are for.

On that computer use `claudlobby --root DATA_ROOT host owner confirm-workspace`, replacing DATA_ROOT with the existing installation's data root. Type the eight digits the page shows, inspect the local issuer/account/workspace and prior-binding preview, then approve locally, and connect afterwards. These are existing-host approval instructions, not installation or native principal provisioning. An existing active binding is inspected and managed through the local owner CLI; a browser never revokes or replaces it.

A stage that was refused, malformed, lost or timed out is uncertain: the proposal may already exist. Never send it again; inspect it on the computer. Forgetting the code in the browser cancels and revokes nothing on the host. The code is never a URL argument, stored, logged or passed to another window. The host is the authority on when a statement or a proposal expires. Enrollment statements share the host's 8192-character limit.

## Connected actions

Ordinary messages, task nudges and task feedback have doors of their own. Every host
operation requires the current native owner, workspace binding and the existing
independent local message/nudge/feedback grant. A read profile, website membership
or coverage count is never an action grant. These local grants are not
workspace-specific; the approved binding and the local grant are checked together.

The v1 message context lists every declared bot and marks the team's configured
manager, the lead the nudge and feedback contexts name, with `lead: true`; address a new
message to that lead by default. HTTP v1 message and v2 task metadata carry the
canonical, unqualified IDs of the one computer they are sent to. A client that shows
several computers keeps its own label for each apart from these IDs, and never sends an
ID to a computer it did not come from. It keeps the original metadata, request ID and
digest of a pending send, never the text.

Context, prepare and receipt have 15-second deadlines; send has 45 seconds. A missing
action grant says nothing about the read session or another capability. Preparation never
sends, and a receipt lookup never resends. Recorded means delivery unconfirmed, delivered
requires the canonical receiver evidence, and neither means that task work or approval
occurred.

A message sent through the connected carrier records where it came from on its
request receipt, outside the request's intent: `provenance` is `{"carrier":
"connected", "account": <the binding's subject>, "binding_revision": <its
revision>}`, taken from the same binding snapshot the action's scope was checked
against. It records the session that sent the message, not proof that a person
typed it. A message sent on the computer records none;
the same request ID with and without it is the same request. The one other shape,
`{"carrier": "setup_finish"}`, is written when a setup finish sends the goal. `request show`
returns the field (and a `provenance` line when present), to a bot without `account`; older
receipts have none.


## First-team setup

A connected session is identity evidence. A fresh computer can return
`setup_only` with the finite `first-team-setup-v2` profile; this is not a dashboard
read profile. Every ordinary read/action still requires the bound recorder and its
existing explicit action grants.

An operator can explicitly approve **one** first-team setup with local
`host owner allow-setup` (see its maintained help). Approval binds the target
fleet, managed source revision and native install directory to the current owner
and workspace. The `revenue-web-app` template takes a repository. The
`local-project` template takes a local project directory. Approval lasts at most
24 hours. It authorizes the connected browser to author a goal, preview the
canonical configuration plan, and explicitly launch that exact plan through the
foreground owner server. Workspace approval alone grants none of this. Setup
status and withdrawal use the local owner CLI. Expired/stale approvals require a
new explicit approval; withdrawal never undoes already-started work. Browser
receipt/session recovery is bounded by the same grant's expiry/revocation and
current owner/workspace binding. After the grant expires, use the stable CLI
and data root from installation to inspect the update on the computer.

```sh
"$CLI" --root "$DATA" host update status --json
```

Match the update's `request_id`, `config_fingerprint` and `target` to the
prepared request, configuration fingerprint and source revision before reading
its `phase`. A missing or different record leaves the original outcome unknown.
A new approval only grants browser access to its own generation.

The preview and launch flow uses POST `context`, `preview`, `launch` and
`receipt` under `/api/owner/connected/setup/`, with the existing exact Origin,
header-only session and private/no-store boundary. Optional setup tables are
created only by local approval. Preview rejects other fleets and target overlay
or project declarations; the whole-host plan must contain exactly the approved
first fleet. Launch checks the rendered plan's inputs before reserving the
update. The preview expires after ten minutes or when its approval expires,
whichever comes first. No browser field selects the install directory.
Launch restarts every bot its plan names in `effects.restart_bots`
(`<fleet>/<bot>`), so a screen warns of a restart when that list names a bot outside
the approved fleet, or is not a list of names. Under the boundary above a first-team
Preview names none.

The browser side saves the approval generation, request ID, configuration fingerprint
and source revision before launch. The owner service reserves the request ID and
fingerprint before dispatch. After a lost response, the receipt reads the original
managed update record. The request a canonical context names wins over a different one
the browser saved. A new generation starts afresh; a null request under the same
generation never licenses a retry. Compatible local reapproval
retains content-checked ownership of its prior declaration, not authority to
launch an expired preview; unrelated authored declarations cannot be overwritten.
Receipts never replan, resume or resend activation. A reservation without an
update record has an **unknown** outcome and requires local operator investigation.
Current installation identity, private owner/workspace/session and the exact
retained grant allow this receipt recovery even if partial activation left an
unbound recorder. This grants no Plane-data read capability. New previews and
launches retain the strict first-fleet boundary. Started canonical work stays
owned and drained after response loss or server shutdown.

When the guided team card carried the messages mark (its scope's grant holds
`"messages": {"sender": "card"}` and its answer the `actor_alias`), the approval
stores `{"alias": "human:<name>"}`. The name must be `human:` and 2 to 40 ASCII
lowercase letters, digits and single hyphens, starting with a letter and not
ending with a hyphen, and not a reserved word (`sender_alias_refusal`); otherwise
the guide stops with `sender_name_refused` and nothing is approved. For that
approval, `context` adds `"sends_goal": true`, and the Preview answer adds
`"sends_goal": true`, `"finish"` and the exact `goal`, which a screen
must show before Launch: Launch approves that text. `finish` is `"computer"`
where this computer's own starter can finish the Launch, by one shared check
(`computer_can_finish`: a Linux service manager, not the managed Mac runtime,
and the stable launcher `setup_handoff_argv` accepts), and `"page"` otherwise. It
is a forecast made before Launch; `setup.finish` (below) is what happened. An
unmarked approval answers exactly as before.

After a healthy Launch, the guide's finish (`--_finish-setup`, run by the setup
page, an operator terminal, or the computer itself after a marked Launch) does
for a marked approval, instead of the three optional cards: it
first checks, read-only, that the approval still stands for an active owner
(otherwise it records `revoked` with reason `setup_withdrawn`, or `stale` with
reason `stale_binding`, and reads or registers no name), and checks again inside
the registration's admission just before the name is written; it then takes the card's name, or the first free `<name>-2` to `<name>-9` (the base cut
to 38 characters) if a recorded person or bot already uses it; registers it;
re-checks the approval, binding and owner and writes the message grant in one
transaction; then, after the same checks plus the grant row, the goal against
the launched configuration, and the computer's update record re-read at send
time (still this Launch's, healthy, at the running revision), sends the Preview's goal to the lead once under a
request id derived from the Launch's. It reports `sent` when a matching receipt
shows sender submission. An unattended receipt must carry `setup_finish`
provenance. Receiver evidence is separate. One finish runs at a time
(`state/setup-finish-<launch request id>.lock`); its record lives in the
approval's Preview row, so running it again answers from that record and never
grants or sends twice. Its answer is `{"state": "setup_complete", "request_id":
..., "messages": {"state": "allowed"|"kept"|"name_taken"|"revoked"|"stale"|"in_progress",
"reason": ..., "by": "computer"|"page"|"terminal", "alias": ..., "renamed": ...,
"goal": {"state": "sent"|"unknown"|"pending"|"not_sent", "reason": ...}}}`.
`by` is a label only: `computer` is set only when the finish ran with no
terminal (`_unattended_finish`). It reports `allowed` only while the grant row
holds; otherwise `revoked` with reason `messages_revoked`. The status run and
`host owner setup-status` carry the same answer and the goal text under `setup`.

Who starts the finish. When the foreground guide drains after the original
Launch is retained, it can start Finish even if the browser disconnected before
the next poll. It checks the same stored marked approval and exact Launch
record. Where `computer_can_finish` holds, the guide starts the terminal's setup waiter
(`setup_handoff_argv`) once, as a detached child: its own session, working
directory `/`, umask 077, stdin `/dev/null`, stdout and stderr written to
`state/setup-finish-<launch request id>.log` (created once, mode 0600, no
symlink followed), and the guide's fixed profile environment. Its one other
descriptor is the Launch's liveness lock, `state/setup-finish-<launch request
id>.alive` (a private regular file, mode 0600): the guide takes it exclusively
before the start and hands it over, so the waiter, and the finish it execs,
hold it until that process exits, however it ends; a lock already held starts
nothing (`waiter_unavailable`). The guide never waits for it. When the Launch is healthy and DONE,
the waiter runs the finish once with no terminal, through the same operator gate;
an approval without the mark is refused there before any output or write. The
Launch's services and timers may still be loading then, so the gate's unit
inventory can find the installed/loaded catalog changed while it read
(`CatalogChanged`). That read proves nothing either way, so the gate is read
again, whole, after 1, 2, 4, 8 and then 15 s waits; the last refusal then
stands. A read refused only because loaded jobs could not be observed (as on a
Mac while Spotlight indexes) is read again too, at most 3 times within 5 s of
the first such refusal. Both share the gate's settle time, `SETTLE_S` (120 s)
from its start: no re-read starts after it, so the gate answers within 120 s
plus one read. Any other refusal stands at once, and so does any other
inventory refusal in a read whose catalog held still. A read whose catalog
changed is read again even when it
also found per-unit issues (they may be the same movement); only a later
complete read passes, and nothing from an earlier read is trusted. In that
mode the finish's line in the log carries neither the name nor the goal. One
attempt. When the unattended finish ends with an error or an interrupt (its
gate's refusal included, and SIGTERM or SIGHUP from its start, which end as an
interrupt), it records `setup.finish` as `{"starter": "page", "reason":
"computer_failed"}`, but only over this Launch's own `{"starter": "computer"}`
and only while no finish has settled a record (none yet, in progress, or a goal
still pending); the page then finishes, as with `waiter_unavailable`. Deaths
that reach no handler record nothing: the waiter giving up (its 600 s wait, a
status read that fails or times out, health errors, a changed operation), the
deadline's exit, or a kill. The status reads those from the liveness lock: a
stored `{"starter": "computer"}` with no finish settled and no process holding
the lock reports `{"starter": "page", "reason": "computer_failed"}` too (read,
not written). The waiter itself writes nothing (it is the stdlib-only stable
launcher). The page can offer Finish after it verifies the original healthy
Launch. The unattended Finish's parent process exits
`UNATTENDED_FINISH_DEADLINE_S` (360 s) after it starts: about twice the expected
send budget, plus the gate's settle time. The kernel releases its lock. A native transport child already
running in its own session may still complete the original paste. A strict
owner send commits the derived request before any native effect. Status
checks that request when a stopped Finish left a pending goal and shows an
uncertain outcome if a send was reserved but lacks confirmation. A later
Finish reads the same request and never sends again when it exists. The
page's Finish and a terminal's have no deadline.
The `launch_handoff` result keeps exactly its five keys.
Before emitting it, the guide records who will finish in the approval's Preview
row, and the status run reports it as `setup.finish`: `{"starter": "computer"}`;
`{"starter": "page", "reason": "not_supported"}` where the check does not hold;
`{"starter": "page", "reason": "waiter_unavailable"}` when the start failed
(the Launch result is unchanged and the guide exits 0);
`{"starter": "page", "reason": "computer_failed"}` when the computer's own
finish then ended with an error or no longer runs (above); or `null` when nothing
was recorded. While `setup.messages` is `null` and the computer's waiter or
finish holds the liveness lock, `setup.finish` is `{"starter": "computer",
"running": true}`. When `setup.messages.state` is `in_progress`, or `allowed` with
the goal `pending`, `setup.finish` also carries `running`: whether a process
holds the finish's lock, or for the computer's finish its liveness lock, now (a
non-creating open and a shared, non-blocking probe, released at once). Either
and not running means the finish that wrote the record is dead: a later
finish resumes it under the same name. `setup.finish` is a display hint; nothing
decides from it. `host owner setup-status` adds the log's path and whether it
exists (`card.log`); the status run sent to a page carries no path.

`active` is an observed canonical activation
state; it does not prove provider credentials, GitHub access, bot health or
business readiness. No JWT purpose, detached activation, general job store,
credential initialization or HTTP schema repair is added. The existing operator
shell, sealed interpreter and native kernel ancestry checks still apply in the
foreground server. This source slice is not cold-host/native/browser acceptance.
