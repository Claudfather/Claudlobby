# Local host workspace approval

A workspace binding records the paired Tailscale owner's approval for one
workspace on this host. The connected read service checks the binding when
issuing a session and serving reads. The pairing and the fleet action
grants have their own lifecycles. [Connected read sessions](owner-connected-read.md)

A local operator uses an explicit data root, outside generated bot/fleet/timer
contexts, with a real terminal:

```
claudlobby --root DATA_ROOT host owner initialize-workspace
claudlobby --root DATA_ROOT host owner confirm-workspace
claudlobby --root DATA_ROOT host owner workspace-status --json
claudlobby --root DATA_ROOT host owner revoke-workspace
```

Replace DATA_ROOT with the intended local installation. Initialization requires
an active native owner pairing and typed INITIALIZE-WORKSPACE consent. It adds
versioned optional tables to the same private owner-access database. Missing,
partial or unsupported optional schema fails unavailable; reads never initialize
or repair it. The original owner initialize door is unchanged.

The host's HTTP bootstrap handler obtains a fresh native principal through
the canonical verifier. `OwnerAccess.workspace().begin(principal, issuer=...,
operational_origin=...)` accepts trusted exact HTTPS configuration, captures the
current owner and binding revisions, and creates a 300-second nonce. Its
`expected(nonce, principal)` returns verifier expectations from that real pending
challenge, never from an unverified token. After pure assertion verification,
`stage(attestation, principal)` freezes the exact metadata, including assertion
identity and expiry. A dataclass constructor is not authentication: this internal
door must receive verified evidence, not browser-supplied JSON. No JWT is stored;
the nonce is stored only as a digest. At most 32 pending challenges are retained:
when all are taken, a new one replaces the oldest, and one waiting for the local
confirmation goes last.

A page and the terminal name a request by eight digits. Both work them out from
the request's digest and the id (`jti`) of the website's signed statement for it, so
nothing more is stored: the first 64 bits of SHA-256 over
`claudlobby workspace link code v2`, a newline, the digest in lowercase hex, a newline
and the id, modulo 10^8, with leading zeros. A request nobody signed for has none.
`tests/fixtures/workspace_link_codes.json` holds examples, and the website keeps a
copy. The digits choose a request and approve nothing, so they are typed in the open.
A code that no waiting request has, that two have, or whose request has run out, is
refused.

`confirm-workspace` takes three codes at most, and never shows one that is
waiting. If a request runs out while its details are read, that was one of the
three, and it asks for the code the page shows then. With a link already active it
stops before it asks. Guided setup takes its own request's nonce through hidden
input instead.

Before the code it displays the exact host, native principal and owner revision.
After it come the issuer, stable application user UUID, workspace UUID, operational
origin and UTC expiry, plus the retained previous binding state, revision and
generation. Then it requires BIND-WORKSPACE. Every such word counts only when typed
after its question: what was typed or pasted ahead is dropped.
It compares the complete immutable preview, including the previous binding
snapshot, again under the existing authority write transaction. It checks the
final write timestamp against the challenge/proposal validity interval, whose end
has no leeway, then atomically consumes
all outstanding workspace nonces and creates a fresh binding generation/revision.
A competing confirmation, changed owner/binding, clock rollback, expiry, altered
proposal or storage failure cannot partially approve or silently retarget it.
Staging the identical verified statement is idempotent; a different statement
cannot replace it or extend its deadline.

The binding persists until explicit local revocation or owner revision loss; the
short assertion expiry limits approval, not the retained binding lifetime.
Status reports absent, active, revoked or stale-owner from retained metadata.
Only the latest revision is current. Status JSON exposes `effective_active`
derived from the current owner and state; retained `binding.active` and
`binding.owner.active` describe the original approval. Connected reads require
the effective binding and a freshly verified owner. Binding timestamps must be
finite and nonnegative. Local revocation also works after a backward clock
correction.
Pending proposals still refuse time before their creation or at/after expiry.
Re-pairing cannot revive a stale binding;
a current native owner must explicitly revoke it before approving a replacement.
Revocation requires REVOKE-WORKSPACE, changes only this binding revision and clears
pending workspace proposals. Reapproval creates a new generation. The pairing,
action grants and running fleets are unaffected.

Removing the saved computer from the website removes its entry from the
workspace list. An existing connected session can still read the host.
To end that workspace's access immediately, use the local revoke command
above. [Connected reads and revocation](owner-connected-read.md#canonical-reads-and-loss)

## Replacing a connection in one write

A computer that was connected before may be paired with another person, or linked to
another account or workspace. `OwnerAccess.replacement()` swaps the whole connection in
one transaction of the owner database: the old pairing, link, sessions, waiting
requests, action grants and unanswered team plans end, and the new pairing and link
stand, or nothing changes. A stored approval of a setup or of a Claude sign-in names the
exact link it was given under, so it stops standing with it. `host owner connect` and
`host owner disconnect` use it ([below](#connecting-from-the-computers-own-terminal)).

1. `connection()` reads what is stored, for a person to see before it ends.
2. `open(person, issuer=..., operational_origin=..., expected=...)` lets exactly one
   Tailscale account, the one its local caller found to own this computer, ask for a
   link for 15 minutes. It prepares missing storage, also on a computer nobody was
   paired with, and drops requests that waited before. Until it closes, only that
   account passes the bootstrap routes below, and `/link` answers it `not_linked`. The
   account can read nothing and start nothing, and the old connection keeps working.
3. `replace(opened, expected_proposal=...)` runs after the local yes to exactly that
   request. It refuses when time ran out, when another `open` came after this one, and
   when the pairing or link changed meanwhile. The ordinary `confirm-workspace` refuses
   such a request, because it says nothing about a connection that ends.
4. `close(opened)` gives up and leaves the old connection as it was. The local caller
   does this whenever it ends without a yes. One that ran out is dropped at the next
   ordinary request for a link, and pairing this computer the ordinary way ends it too.

`end(expected=...)` ends the pairing and the link together and starts nothing. History
stays in both cases: ended pairings and links keep their rows.

An action asked for by a session checks that session and its grant once more right before
it hands its work over, so one that is still being prepared when the write lands is
refused. One that was handed over already completes, as after any revocation.

A kill or a power loss during a write to this database leaves the state from before it
or from after it, never a mix. The next read undoes a half-written part first.

## Connecting from the computer's own terminal

On a Linux computer that already runs teams, one command connects it to the person's
own account on the website:

```
claudlobby host owner connect
claudlobby host owner disconnect
```

`connect` needs two things first: the owner service with the website's two addresses in
this computer's settings (`host.jobs.plane-owner`,
[persistent serving](observable-plane.md#private-socket-owner-server-and-source-binding)), and
Tailscale signed in to a person's account, with web certificates turned on. It never
writes the settings file and never stops or restarts a bot.

1. It looks at everything and changes nothing. Whatever stands in the way is named with
   what to do: an update that didn't finish, a second Tailscale, another use of port 443,
   a public address (Funnel), a service file that isn't ours, records of another computer.
2. It lists what a yes changes, only the lines that apply, and asks. No is the default.
3. It asks for this computer's password with `sudo`, every time, and gives the rights back
   after the last step. Until then nothing has changed.
4. It ends another person's connection, if there is one. Then it makes the owner storage,
   marks the records as this computer's own (as `bind-source` does) and waits until the
   owner service answers. As root it runs only the system's own programs: it writes the
   [owner relay](#serve-target-the-owner-relay)'s two unit files, enables its socket, points
   Tailscale Serve's port 443 at it and lets the account's programs run without a login.
5. It asks its own address for the public line of `/owner`, through Tailscale's port and
   with the certificate checked. That proves relay, Serve entry, certificate and service.
   It doesn't prove Tailscale's access rules, or that another device finds the way.
6. It takes the eight digits that the person's own page shows, says which website asks and
   since when, and asks once more. That yes makes the account this computer's only
   connection in [one write](#replacing-a-connection-in-one-write), for reading only until
   the next question is answered.
7. With the connection in place it asks which of the teams the person may also write to and
   answer, and under which name the bots see them. No is the default. A yes stores, team by
   team, what `host owner allow-actions --capabilities messages answers --register-actor`
   stores: ordinary messages and answers to bots' questions for that team, that name and this
   connection, both in one write. This one yes stands for the two typed confirmations there.
   It gives no nudges, comments, project changes or answers to requests that wait for an
   approval. A bot does take a message or an answer as the person's own words, so also as a
   yes to what it asked.

A later run, on a computer in order, says which teams the person may write to and answer, and
asks only about the others. A team that may be written to but not answered, for example one
allowed by an older version, gets a question of its own, after the one about writing. A run
that ends at one of these questions has allowed nothing new. The question names the name they have already, if it is one name for
every team. This needs no password. `disconnect` ends these permissions with the
connection, and so does connecting another account. `host owner revoke-messages` ends writing
and answering for one team, in one write; `host owner revoke-answers` ends only answering, and
an answer that still waits for its bot isn't sent after either; `host owner revoke-workspace` ends only the link and leaves them. The name can't be a
role's or a bot's id, and a name that the records here already give to a person needs a yes
of its own.

The connection of the same person stays as it was until the second yes. Every end reads the
computer again and says what is true then: whether a website can read it, and which files
and address are there. Every step looks before it acts, so the command can run again after
any end; for a connection that the website can't reach any more, for example
after the computer got another name, that repairs the address and asks for no digits.
Every question ends by itself, because an update waits for a command that still runs.

`disconnect` ends the connection first, without a password and also while an update is
unfinished. Then it takes away the Serve entry, the relay's two files and its socket, also
what a stopped run left half made. Teams and their history stay, and so do programs that run
without a login; it names the command that turns that off. Tailscale can only take off the
entry of the computer's present name; an older one is named and leads nowhere.

An account that can't use `sudo` can't connect this way. macOS can't yet.

## Optional HTTP bootstrap precursor

The foreground owner server accepts `--workspace-issuer` and
`--workspace-origin` together as exact fixed HTTPS origins. Its bootstrap
routes accept POST and OPTIONS at `/api/owner/workspace/challenge`,
`/api/owner/workspace/stage` and `/api/owner/workspace/link`. Startup checks the
optional schema and dependencies
without initializing them or fetching keys. No ambient configuration is used.

The operational caller omits host credentials; these routes reject Cookie and
Authorization and require exact configured operational Origin, host, JSON and
intent. Their finite preflight allows only POST, Content-Type and
X-Claudlobby-Owner. Native contained Serve/WhoIs identity must be the current
paired owner; Origin is not identity. Headers/errors are private/no-store and
never expose assertion, private paths or exception details. While a replacement is open,
its next owner takes the paired owner's place on these routes. Local confirmation
remains mandatory; staging does not issue a session, read or action grant.

Challenges accept only `{}` (1024 bytes), stages only `{nonce,assertion}`
(16384 bytes; assertion8192 ASCII characters), with duplicate/unknown fields
refused. Eight owned workers include body/identity/key/DB work and survive caller
response cancellation; body has a five-second total bound and bootstrap a
35-second response deadline including threadpool wait. Every queued local call
checks the deadline again before starting; no new begin/stage starts after it.
SQLite locks remain bounded by the existing five-second timeout; already started
local work stays owned/counting until completion and can finish with an unknown
response outcome. App shutdown stops admission, cancels owned async work once
and drains started local calls before completing the read app lifespan. Lost/denied response may leave a staged
proposal: inspect locally rather than automatically replaying. Closing admission
uses fresh native identity and exact challenge/proposal in one read transaction,
including expiry/owner/binding/installation; it never confirms or renews.

A page that shows a code asks at `/link` whether it was approved. It sends exactly
its own `{subject,workspace_id}`, both canonical UUIDs, and gets
`{version,state,issuer,host_uid}`: `linked` for exactly that account and workspace, the
issuer it names and this page, under the current pairing; `other_link` when another link, or
one from an earlier pairing, is in the way, without saying whose; or `not_linked`.
It is a read. It opens no session and works before any link exists, which the
connected routes do not. Workspace storage must be prepared, as for the other two:
without it the answer is `unavailable`.

One fixed issuer `/api/auth/jwks` is fetched without credentials, redirects or
ambient proxies, with verified TLS, three-second inactivity and eight-second
TOTAL bounds including lock wait/body/key validation. Raw identity-encoded JSON
is limited to64KiB/eight public Ed25519 keys. Whole-set cache lives only in memory
for300 seconds under wall and monotonic clocks; rollback expires it. Refresh
attempts have a30-second cooldown, including failures. Unknown kid is only a
bounded, finite-header refresh hint only; malformed/unsupported warm-cache
headers use existing fresh bytes for local refusal without consuming cooldown.
Signature/claims still pass the maintained pure verifier. No stale-cache
fallback or generic discovery. Removed keys may remain trusted until expiry;
local owner/workspace revocation supplies immediate host enforcement.

The browser requests a signed host assertion from the website
and stages it directly on the selected host. Local owner approval precedes
session issuance. Browser local-network consent and native Tailscale ingress
require a check on a real device. [First-use workspace approval](owner-connected-read.md#first-use-workspace-approval)

## One way for a browser to reach this computer

Each browser signs in to Tailscale itself and talks to this computer's private
service. No other computer reads on its behalf: there is no published entry, and
no workspace member on the network that a computer could approve.

A computer set up with an earlier version may still hold a workspace connector
approval in its owner database. No request reads it, and it adds nothing to an
owner or browser session. To see it and remove it, with any credential stored
beside it, run this in a terminal on the computer:

```sh
claudlobby --root DATA_ROOT host owner revoke-workspace-connector
```

The command shows the approved node and asks before it removes anything.

A Linux computer that tried the published read entry may also still have its two
system services. The entry can no longer start, so stop both with an account
that can administer the computer:

```sh
sudo systemctl disable --now claudlobby-workspace-read-entry.service claudlobby-workspace-connector.service
```

## Before the first team

An assembled sealed release can explicitly prepare identity and owner authority
with `claudlobby --root DATA_ROOT host owner initialize --before-first-fleet`.
The terminal confirms this preparation; the default `initialize` behavior is
unchanged. The optional preparation marker is recorded in the unpublished
initialization transaction, before complete authority bytes are published;
absence of a recorder alone never enables setup fallback. Ordinary authority
without this optional marker never triggers automatic source binding on resume.
No release selection, begun activation, runtime, recorder, queues, or
unknown Plane files are accepted as a fresh host. Pairing and workspace approval
grant neither activation nor fleet actions. Private reads remain recorder-bound.

If initialization is killed, private `.owner-access-*` temporary files or their
SQLite sidecars can remain in `state/plane`. The fresh-host check deliberately
refuses these unknown files. With initialization and the owner server stopped,
inspect the exact files and remove only confirmed abandoned, operator-owned
0600 regular temporary files, then retry initialization. Never remove
`owner-access.db`, its sidecars, recorder data or unfamiliar files to force
fresh-host admission; use the existing recovery path instead.

For this pre-activation state the owner server defaults to the private
`state/owner/owner.sock`, outside recorder storage. An explicit socket must also
be outside `state/plane`; existing hosts retain their original socket default.
After first activation, keep the original socket; no socket is moved
automatically. The owner relay reaches only the default path.

### Serve target: the owner relay

Tailscale Serve does not point at the owner socket. Its target is the
root-owned relay socket `/run/claudlobby-owner-<uid>.sock` (owner and group
root, mode 0600). A relay reaches the account's own listener
(`state/owner/owner.sock` under its home) as that account. The root preparation
bundle (`linux-system-v1.sh`) installs two system units per account uid in its
System tools step, then reloads the system manager and enables the socket:

- `claudlobby-owner-relay-<uid>.socket` listens on the relay socket.
- `claudlobby-owner-relay-<uid>.service` runs `systemd-socket-proxyd` as the
  account, with no new privileges, no network beyond Unix sockets and an empty
  capability set.

The Serve step refuses (`relay_unavailable`) unless all of these hold:
- both unit files are exactly as written;
- the system manager loaded each unit from its own file, with no drop-ins and
  no reload pending;
- the manager reports the expected account, limits and target for the service,
  and the expected socket settings;
- the socket unit is enabled and active;
- the socket is root-owned with mode 0600.

A Serve route that still holds the previous target for the same home is
replaced by that step; any other route on port 443 is refused as before. The
owner service itself is unchanged.

If System tools stopped after writing one unit file, the next System tools
proposal reads the relay as `partial` and writes only the missing file. A file
is written under a temporary `.claudlobby-*` name and then linked to its own
name. If System tools stopped between the two, the file has a second name. The
next proposal also reads that as `partial`; once it is approved, the run removes
the temporary name and keeps the file. If the
files were written but never loaded, the next run reloads the manager before it
enables the socket. A unit file that is not exactly the one System tools writes
is never completed or replaced (`relay_custom`).

Activation runs in this order: reload, check the units as the manager loaded
them, enable the socket without starting it (`enable --no-reload`), reload
again, check again, then `start`. Enabling a unit makes systemd report every
unit as needing a reload until the next one, so the second reload is what lets
the second check pass. `start` never reloads, so what starts is what the second
check saw; the running relay is then checked once more. If enabling, the second
reload or the second check fails, the run disables the socket again (`disable
--no-reload`), so the next boot does not start what was not proved. If that
fails too, the code is `relay_left_enabled`: the socket may still be enabled, so
remove the relay by hand, as below. A run killed at that moment can also leave it
enabled; the next System tools run checks it again.

To remove the relay by hand: `systemctl disable --now
claudlobby-owner-relay-<uid>.socket claudlobby-owner-relay-<uid>.service`,
delete the two files in `/etc/systemd/system/` (and any `.claudlobby-*`
temporary file an interrupted run left there), then `systemctl daemon-reload`.
Point Serve elsewhere (or reset it) first, or the route has no target.

An earlier Serve request whose reply was lost stays uncertain. Its request is
never sent again. The first later request that observes the earlier request's
exact route on the same account, node and profile records that observation in
the earlier receipt (`reconciled`). The earlier request keeps its state and its
unknown causality. Later requests are then not refused because of it, even
after the route moves to the relay. A request whose route has never been
observed still refuses (`prior_operation_uncertain`) until the computer
restarts; nothing of the request can outlive that. A restart of the Tailscale
daemon does not stop the earlier request's route from being recognised. Status
reports the observation as `reconciled`. The readiness probe's `uncertain` also
leaves out a reconciled receipt. It cannot see a restart, so an earlier request
that no longer blocks anything still reads as uncertain there until a later
request observes its exact route, which may never happen. A System tools run
stopped by hand also stays uncertain there.

While System tools or an index refresh runs, its status may carry
`last_activity_at`: when apt last changed a file it writes as it works. It is a
time only, taken from file dates; package output is still discarded. A package's
own script can be silent for long, so an old time does not prove a stuck
install, and the field is absent when nothing is known. A run that had begun
and was stopped by hand (`systemctl stop`) no longer holds back the next one by
itself; packages it left half installed still do
(`package_intervention_required`), and so does a half-made team account.

First activation preserves only validated private owner authority files. It
attests its newly initialized recorder with the existing source-binding owner
before ingest or bots start, then permanently retires the preparation marker.
Bootstrap resume can retire it again but cannot rearm it; loss of external
recorder/selection/runtime files never makes a used installation fresh again.
Imported/existing recorder data still requires
explicit source binding and the established activation/recovery path. Browser
team launch authority and actual cold-host acceptance are separate work.
If ordinary owner authority was initialized after an interrupted bootstrap,
inspect the recorder's identity and use
`claudlobby --root DATA_ROOT host owner bind-source` before resuming the same
activation. Resume never silently attests existing recorder data.
