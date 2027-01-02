# Owner operations over a Mac SSH connection

A managed Mac has no admitted HTTPS owner door. The browser reaches it over the
SSH connection the person already authenticated, and that connection carries the
same owner operations the HTTPS door serves. This page is the source contract.
It has been exercised with synthetic fixtures only: real Remote Login behavior,
the source address a real `sshd` reports and the native principal it resolves to
have not been observed on a Mac, and nothing here claims they have.

The Linux and HTTPS paths are unchanged. The private Unix socket verifier, the
grant and workspace schemas and the Tailscale principal namespace are the same
ones every other transport uses.

## Entry

The immutable prelude `claudlobby/preinstall/owner-guide-v1.sh` has four closed
modes: `setup`, `status`, `api` and `computer` (the computer run, below). `api` reads the same one-line installation
admission as the guide, refuses when the session has no `SSH_CONNECTION`, and
then executes the admitted stable launcher as `host owner api --stdio`. The
prelude passes the server's `SSH_CONNECTION` through without reading it for
identity. The browser sends a fixed command with no environment requests.

One `api` process carries exactly one operation and exits after its drain. It
holds the stable launcher's runtime reader for that time only. The one exception
is a provider sign-in conversation (below): one process, one bounded attempt.

## Who is asking

`claudlobby/plane/owner_ssh.py` captures `SSH_CONNECTION` once, before the fixed
profile replaces the environment. The four fields must be canonical, both
addresses must be tailnet addresses, and the destination must be one of the
addresses the native daemon reports for itself. A missing, malformed or
mismatched tuple refuses; `SSH_CLIENT` is never used instead.

The captured client address is resolved through the same bounded policy as the
HTTPS door (official realm, then WhoIs, then official realm again), on every
operation. No frame, header, account name, UID or existing grant selects the
principal. The Unix socket verifier is not reused with a fabricated scope.

This rests on the existing trusted-account boundary. A process running as the
same account, or as root, can rewrite its own environment; that adversary is out
of scope here exactly as it is for the private socket.

## Frames

Frames are canonical sorted ASCII JSON, one per line, with `version`, `type`,
`seq` and `session_id`. Unknown or duplicate fields refuse.

| Direction | Frame | Fields beyond the common four |
|---|---|---|
| server | `hello` | `profile: "owner-api-v1"` |
| client | `start` | `profile`, `expected_uid`, `source_revision`, `binding_sha256`, `operation`, `input`, `token`, `last_event_id` |
| server | `headers` | `status`, `headers` (only `content-type`, `cache-control`, `retry-after`) |
| server | `chunk` | `chunk_id`, `data` (base64, at most 16384 decoded bytes) |
| client | `ack` | `chunk_id` |
| client | `cancel` | none |
| client | `call` | `call_id`, `operation`, `input`, `token` (sign-in conversation only) |
| server | `reply` | `call_id`, `status`, `headers`, `data` (sign-in conversation only) |
| server | `end` | `status`, `bytes_sent`, `cancelled` |
| server | `error` | `code`, `retry: false` |

The server sends one chunk and waits for its `ack`. `end` is sent only after the
policy handler has returned or been cancelled and drained, the owned components
and the application lifespan have shut down successfully and the control reader
has joined. A failed or timed-out shutdown is an `error`, never an `end`. Every
owned component shutdown is attempted and the control reader is always stopped and
joined; a cleanup failure never replaces an earlier carrier or operation failure
(an incomplete response included), and surfaces only when there is none. A
handler that returns is not by itself a response: a normal `end` needs the final
body (`more_body` false) acknowledged, or an explicit caller `cancel`. A caller
`cancel` stays `cancelled: true` even after the final body was acknowledged
(completion and cancellation are independent; this never makes a dispatched
mutation safe to replay). A response a canonical finite read abandoned, or a
started response with no final body that nobody cancelled, refuses with
`response_incomplete` and sends no `end`. A normal `end`, cancelled or not,
exits 0. `end` alone releases nothing: the runtime lease is released only by the
process exit that follows. A refusal sends `error` and exits 4. A cancel that
arrives before any response headers ends with `status: 0, bytes_sent: 0,
cancelled: true` and exits 0; the operation never reaches a policy handler if
the cancel arrived first.

A channel that closes without a complete `end` and a process exit is unknown to
the caller. Nothing is replayed: a mutation keeps its original request ID and is
recovered by inspecting that original.

The operation names and input fields are a closed set compiled into internal
routes (`operation_request` in `claudlobby/commands/owner_api_stdio.py`). There
is no caller-selected method, path, header, command or environment. Cookies do
not cross this transport.

## Provider sign-in: one conversation per attempt

The provider sign-in attempt lives inside one process: its worker thread, its
terminal child, the sign-in link and the code hand-off are held in memory, and
the retained record admits one current attempt (another attempt ID only after an
ending it reports as retryable; see **Try again** below). A one-operation process
would start that attempt and then cancel it in its own mandatory drain. So on
profile `owner-api-v1`, `setup-signin-begin`, `setup-signin-code` and
`setup-signin-cancel` still refuse with `operation_requires_persistent_owner`
before any policy code runs, and `setup-signin-status` stays a read.

Profile `owner-signin-v1` is the owner of one attempt. The prelude, the fixed
command, the `hello` bytes and the `start` fields are the same; only the
`profile` value differs. Such a start must carry `setup-signin-begin` with a null
`last_event_id`, and anything else is `invalid_request`. A core that predates
this profile refuses it the same way, before any policy code. The process then
keeps one policy app (and so one setup door, engine and attempt owner) until it
exits. This has been checked with synthetic fixtures only; a real `setup-token`
run over SSH has not been observed.

**Calls.** Begin is call 1. Each later `call` names `setup-signin-status`,
`setup-signin-code` or `setup-signin-cancel`, with `call_id` 2, 3, … up to 512
and the generation and attempt ID of the start. One call is outstanding at a
time, and a call is outstanding until the final byte of its `reply` has been
written and committed. Input reads and the final output write with its commit run
as short nonblocking steps under one I/O owner: each syscall sets the descriptor's
nonblocking flag for that step and restores it, and would-block or a short write
returns to a readiness wait outside the lock (never held while waiting). A
frame is classified once, by the commits that owner had counted when its bytes were
read. A frame already read while a reply is blocked or half written stays early,
however soon the write finishes; no timing threshold decides it. Order is defined by
complete frames observed and writes committed, not by packet arrival. A cancel or
fault stays readable during output backpressure and halts the reply write in its own
thread, so the drain starts while the peer is still not reading; the writer is joined
before return. A reply left half written leaves the channel torn: a truncated reply never produces a
successful `end`, and nothing further is written. Cancellation during delivery is
incomplete, and earlier carrier errors remain preserved: a disconnect or
`invalid_request` already seen keeps its precedence, and a write failure or timeout
can be `output_unavailable`. A `call` that arrives before
the previous `reply` is complete, repeats or skips an ID,
names another operation or identity, or follows the closing reply is refused as
`invalid_request` when it is read; it is never held for later and never reaches
policy code. A frame that follows a completely written reply is an ordinary next
call and is admitted. There are no `headers`, `chunk` or `ack` frames on this profile.

Every call is compiled by the same `operation_request` and sent through the same
policy route as any other operation, so the principal, bearer token, workspace
binding, grant, generation and expiry are checked again each time. The carrier
keeps nothing from an earlier call as authority, and adds no session renewal.
The browser side therefore holds its own renewal while a conversation
is admitted or live (explicit, automatic and setup-only alike), renews once
before begin unless at least 645 seconds remain, and does not begin if that
renewal is not confirmed. That margin covers the 630-second conversation plus
admission. Begin waits for any renewal already in
flight (a redundant request never replaces it), and the approval stands across that
confirmed renewal; real expiry, sign-out or a changed reference still end it. It never extends a session locally;
disconnect, expiry or disposal ends the hold, an unknown answer does not.
The attempt's worker keeps the reader it was started with: a renewed, revoked or
expired session stops the attempt, and its final state may then be unreadable.

**Replies.** `reply` carries the call's status, the same three allowed headers
and `data`: the base64 of the whole response body, at most 16384 decoded bytes
(a larger body is `output_limit`). The carrier never writes a body of its own.
A reply is a receipt for one call. It says nothing about the process: a caller
must keep its channel slot, job and lease, record a live reply as
`call_complete` with the remote state unknown, and treat the conversation as
finished only after `end`, end of output and the process exit.

**When the conversation closes.** The carrier reads this from the reply it just
sent, never from whether the worker is alive:

| Reply | What follows |
|---|---|
| 200 naming the original attempt as `starting` or `waiting` | the next call is awaited |
| 200 naming it as `connected`, `needs_attention`, `cancelled` or `unknown` | drain, then `end` |
| any reply to `setup-signin-cancel` | drain, then `end` |
| not 200, to `setup-signin-code` | the next call is awaited (the one retry) |
| not 200, to begin or `setup-signin-status` | drain, then `end` carrying that status |
| 200 that does not name the original attempt | `invalid_response`, no reply, no `end` |

A refused code and a refused authorization are the same `403` with
`{"state": "denied"}`; the carrier does not tell them apart. Sign-in succeeded
only when a 200 reply says `connected`. A begin that is refused, or that finds an
attempt retained by an earlier process (read as `unknown`, reason `interrupted`,
or as its recorded final state), closes at once and starts no worker. The carrier
never creates, resets or replaces an attempt, and a new setup approval does not
either: a retained attempt that is unresolved, or that ended after its code reached
the CLI, needs owner recovery.

**Try again.** The one exception is decided by the retained record, never by the
carrier. Status replies carry `"retryable": true` only when the attempt ended
`needs_attention` with reason `timeout`, or `cancelled` with reason
`effect_uncertain` (an explicit cancel, or the drain of a lost or idle
conversation) or `service_stopped` (the process running a link sign-in was told
to stop, as when its tab closes), its record says no code reached the CLI
(the host commits that before it types a code; a row from before that column
existed never qualifies), fewer than ten attempts exist for the approval, and no
worker of it is alive in the answering process. A worker writes its terminal row
as its last act, after reaping its child (a reap it cannot prove reads `unknown`),
so that row is the proof that an earlier process's attempt has stopped. A later
conversation whose begin names a new attempt ID then retires the old attempt and
starts the new one under the same grant, generation and admission, with every
check a first attempt gets, `credential_already_present` included. A retired ID is
never admitted again. The conversation that lost or cancelled an attempt never
admits its replacement: it drains and ends, and only a later conversation's begin
can. Every other ending, and any ending after a code was delivered, stays as above.

**Drain and `end`.** Closing always runs the same drain: no more calls, the
handler in flight is cancelled and awaited, the owned components shut down
(which cancels the attempt and joins its worker and child), the lifespan shuts
down, and the reader joins. `end` has its usual shape, with the status of the
last reply and the total reply bytes, and is sent only after all of that
succeeded. It is never a per-call receipt. A caller `cancel` frame closes the
same way with `cancelled: true`. End of input, a signal, a malformed frame, an
expired bound or a failed drain sends `error`, exits 4 and sends no `end`.

| Bound | Value |
|---|---|
| Start frame | 15 s |
| One call, observed by the carrier | 20 s (the policy route keeps its own 15 s) |
| Idle between a reply and the next call | 45 s |
| Whole conversation, from the admitted start | 630 s; no frame renews it |
| Provider attempt | 600 s |

These bound what the carrier admits and waits for. They are not proof that a
process stopped: an expired bound starts the drain, and the drain still joins
the worker without a timeout of its own. The process never exits, and so never
releases its runtime reader, while that worker is alive.

**Following an attempt.** While the attempt is `starting` or `waiting`, a client may
send one status call about every two seconds (at most 315 in 630 seconds), never
overlapping a code, cancel or another check. It keeps the same read-only call going,
no more than 45 seconds apart, while the person is in the provider's own tab: an idle
conversation drains and cancels the attempt. It stops at a terminal state, an error or
an expiry, and never begins again by itself. Only the person's own try again, offered
while the latest answer carries `retryable`, mints a new attempt ID.

A `waiting` reply that carries the link also carries `expires_at`: in whole host-clock
seconds, the last moment the host accepts a code, 20 seconds before the earlier of the
attempt's timeout and the setup approval's expiry. A later code is refused
(`signin_code_unavailable`), so a code is never cut off mid-exchange by the timeout. An
attempt with no code taken by that moment ends there as `needs_attention`/`timeout`. A
begin is refused (`signin_approval_ending`) before anything is staged when the approval
has less than 50 seconds left (the 20-second margin plus a 30-second code window), and
`retryable` is reported only under the same check, so an offered try again is never one
that begin would refuse.

A client saves the ID a try again replaces beside the new one before it sends the begin.
After a lost answer, a context that still names the replaced attempt shows only that the
new ID is not admitted yet: its begin can still commit. The client keeps both until an
answer names the new one, and refuses a third. The link and code are cleared when the
attempt is lost. Preview and Launch stay blocked while a sign-in is open; the canonical
policy and the drain remain the authority.

**Afterwards.** Once the process has exited, `setup-signin-status` on
`owner-api-v1` with the original generation and attempt ID reads the retained
record. An attempt still owned by a live conversation reads there as `unknown`,
which is an observation, not proof that the child stopped. Preview stays blocked
by the website while a conversation is live, and while a provider-requiring context
has no attempt confirmed connected (none, unknown, cancelled or needs_attention).

## The guide on an SSH-controlled Mac

The typed guide (`host owner setup --stdio`) captures the same server tuple when
its fixed profile is the managed Mac runtime. It then runs without a listener:

- its `prepare_directories` proposal also creates one private settings file,
  the host override, containing only `plane-owner: enroll: false`. The file is
  created only when absent. An existing file is never read for repair,
  replaced or rewritten, and an existing policy that still enrolls the owner
  service stops the guide;
- pairing, workspace approval and setup approval use the same local
  confirmations as every other transport, while the browser's side of each
  arrives as a sibling `api` operation;
- its `pairing_ready`, `workspace_ready`, `preview_launch_ready` and
  `launch_handoff` frames carry `transport: "mac_openssh"`.

No owner service is enrolled to keep the computer reachable. Reopening after the
handoff means a fresh authenticated SSH connection.

## Starting the guide again over its own orphan

Over the browser carrier, the typed guide serves Preview and Launch from its own
foreground process. If its page closes without cancelling, that guide can stay
alive and keep the owner socket, so a guide started again for the same approval
would be refused with "owner socket already has a running server". From
`preview_launch_ready` until it exits, the guide holds a private record beside
the socket, `owner.sock.guide`. The record names its approval's generation and a
random token, under a lock that ends with the process. A guide started again
checks two things. A live guide must hold the record. The retained approval must
be allowed, active and without a Launch, exactly the one this run would approve,
and of the generation the record names. If both hold, the new guide reads the
store again, then writes `owner.sock.guide-stop` naming that guide's token. Between its waits the
earlier guide checks for that request after its Launch hand-off check. It then
stops as a cancel does: it drains its server and keeps the approval and its
generation, and its error frame says `continued_elsewhere`. That frame tells its
page (an orphan's, or one still open in another window) that setup went on in
another window. A page should say so plainly and must not reopen by itself, so
two windows never keep stopping each other. A Launch retained first is handed
off as before, and so is one retained while the server drains. The new guide waits
up to 30 seconds for the record and the socket to be released (a cancel still
ends the wait), withdraws its request, then serves. It never asks a guide of
another generation, a guide past Launch, a guide with no record or any other
listener. Those, and an earlier guide that does not stop in time, keep the
refusal. The SSH-controlled guide has no listener and holds no record. Nothing
new crosses the carrier: the page sees the same wait until `preview_launch_ready`.

## The computer run

`computer` (operation `owner-guide-computer-v1`) executes the admitted launcher
as `host owner setup --stdio-computer`. It asks the cards that add a computer,
in this order and each only if an earlier run has not: `prepare_directories`,
`initialize_owner`, `pair_owner`, `initialize_link_storage` (one card for both
storages a workspace link needs) and `bind_workspace`. Then it drains its own
listener and asks `start_workspace`, which dispatches the start with no team.
With no intent it never asks a Claude, team, answer or project card, and the
link, team, answer and project intents are refused `not_here` over SSH. Its state frames are the existing
`pairing_ready` and `workspace_ready`, then one `type: "result"` frame:

| Result | Fields beyond the common four | Meaning |
|---|---|---|
| `computer_starting` | `state`, `request_id`, `config_fingerprint`, `target` | The start is dispatched or under way; the run exits so the updater can proceed |
| `computer_ready` | `state`, `origin`, and `transport` over SSH | The computer is started; on Linux its lasting service answered `/owner` |

After a declined card the next run asks the cards that remain, from the
declined one on. After the hand-off it is the way back in and asks no card: on
a started computer it answers `computer_ready`, and while the start is under
way `computer_starting` with the same identifiers, read without a card or a
dispatch. It never waits for the updater, never continues a record and never
answers `computer_ready` in the process that dispatched a start. Its refusals
are `type: "error"` frames, as today's guide sends them (`code`, `state:
"stopped"`, `retry: false`): `use_full_guide` when today's guide retains a
first-team approval or Launch, or the computer is in any other state;
`start_failed` when the start stopped, with `line` (display text only; it can name a
path under the account's home) and the record's `request_id`;
`service_silent` when the computer is started and its lasting service did not answer
within 15 seconds or is set up for another address, so that trying the start again is no cure;
`workspace_link_differs` when this computer keeps a workspace link that ended, that is
from an earlier pairing or that belongs to another website, which this run never replaces;
`revision_differs`, from the prelude itself, when the installed revision is
not the requested one. A computer part-way through today's cards, with no
approval or Launch retained, is taken over by this run. A stopped start is continued by its request
id over the account channel, never by a run: while its record is in maintenance
no run can begin.

Its admission line and its `start` frame carry one more key than today's guide,
`update_record`: `null`, or the `request_id` and `target` of the update record
the client read. A computer's receipt keeps the revision it was prepared at for
good and is never rewritten. The computer run is admitted at that revision as
today's guide is, or at a later installed revision only when `update_record`
names the record on disk, that record is `done` as strictly as today's finish
reads one (an empty health table, out of maintenance, configuration committed,
no stage error), it ends at the installed revision, and the receipt's revision
is an ancestor of it. The
prelude only skips the receipt's revision for this mode; the record and
ancestry checks are the profile's and the run's. Everything else is checked as
today: the receipt's shape, the binding, the system Python and the installed
source exactly at the requested revision. `setup`, `status` and `api` keep
their request keys and their own admission; one more key refuses them.

**Intent-first.** A team, answer, project, `run_team`, `settings`, `add_bot`, `set_lead` or `take_off` run may be the first guide a page
sends to a started computer, with no status read and no plain computer run before it.
Its admission line and `start` frame carry `binding_sha256: null` and
`update_record: null`, together with `start_team`, `answer`, `project`, `run_team`, `settings`, `add_bot`, `set_lead` or `take_off`; a null binding
with the link intent, with no intent, with a named record or in any other mode
is `invalid_request`. `expected_uid` and `source_revision` stay required: the
page takes the account id from its read-only check and the revision from its
own pin. The computer then does what the skipped reads did, each before any
card and writing nothing: the account must be that account id; the installed
source must be exactly that revision (`revision_differs` from the prelude);
the whole preparation receipt is read as for any guide, and its binding is
this computer's own; a revision past the receipt's is admitted only by the
update record on disk, read as strictly as a named one (`installation_changed`
otherwise). A retained setup approval or an unrecognised state refuses
`use_full_guide` first. Then, in this order: `not_here` (not Linux, or over SSH),
`not_started`, `use_full_guide` when the update record is anything but a clean
finish (an update or a team launch under way, or one that stopped; a settings,
project or new-bot change refused over a clean finish changed nothing and still counts as
one, here and at the admission), and
`start_failed` when the lasting service does not answer within 3 seconds as
`computer_ready` requires. Only then does the run take its intent, with its own refusals and
card. A page may answer any refusal before the card once with its full
sequence. A start that carries a binding is checked as before.

## Updating a started computer

The preparation script `host-install-v1.sh` has three more actions. Each reads
one canonical line, then EOF: `schema_version` 1, `expected_uid` and the
action's own keys. Another key, a missing key or a line that is not canonical
is `invalid_request` (exit 2). Each answer is one line of at most 8192 bytes:
`schema_version`, `operation`, then the answer's fields, or `state` and `code`.

| Action | Operation | Request keys | Answer |
|---|---|---|---|
| `update-status` | `host-update-status-v1` | `compare_revision` (optional), `ingress_node_key` (optional), `system_leaf_sha256` (optional, with `ingress_node_key`), `browser_status_version` (optional), `expected_update` (optional, with version 2), `detail_version` (optional), `closed_version` (optional), `bots_version` (optional) | `state` (`absent` or `recorded`), `recorded_revision`, `installed_revision`, `receipt_is_ancestor`, `binding_sha256`, `setup` (`untouched`, `in_use` or `started`), `interpreter` (`same` or `changed`), `update` (or `browser_status` when requested; with `bots` in it when asked), `relation` (`same`, `ahead` or `other`) when asked, `closed` when asked, `system` (`settled`, `optional` or `unsettled`) when asked, and `ingress` (`exact`, `differs` or `unknown`) when asked |
| `update` | `host-update-v1` | `expected_installed_revision`, `target_revision`, `closed_version` (optional) | `state` `updating`, `request_id`, `target` |
| `update-continue` | `host-update-continue-v1` | `request_id`, `closed_version` (optional) | `state` `updating`, `request_id`, `target` |

`ingress` tells a client whether it can leave out the root ingress card
(`linux-system-v1.sh`, kind `ingress`) because that card would change nothing.
`ingress_node_key` names the node the client expects (`nodekey:` and 64
lowercase hex digits). The script then reads, last and writing nothing, the
system `tailscaled`'s local API (`status`, then `serve-config`) over its
root-owned socket from a peer running as root; the executable behind that peer
is not checked, because an ordinary account cannot read it. The answer is
`exact` when the daemon is `Running` with `TUN`, at a `Version` the root card
admits (any qualified release, so an automatic Tailscale update alone never
turns `exact` into `differs`; see "Tailscale releases" below), its own `PublicKey` is the named key, its DNS name is a `ts.net` name
listed in `CertDomains`, and Serve already holds exactly what the card would set
for this account and uid (the root-owned relay socket for that uid, see
`owner-workspace.md`): the card's own predicate (`ingress_after`), copied byte for
byte and held to the original by a test. Routes on other ports do not matter, as
they do not to the card. `exact` means only that the card could not change
Serve, not that the card would succeed or that a root ingress receipt exists,
because the card also checks what this read does not or cannot: the daemon's
executable, the current profile, the configuration's ETag, operations pending in
the root store, the account's shell and the shape of its home, and whether the owner relay is in place. For the
team account `claudlobby` the card also needs that account to exist and still
conform: its own ids and group only, `/home/claudlobby` private to it, a locked
password, no expiry and no subordinate ids. It is
`differs` when a fact read is otherwise or the card would refuse what Serve
holds (Funnel on the route, another mount or another target on port 443, a TCP
forward on 443, another account's socket). It is `unknown` when anything could
not be read within the read's own time (at most 4 seconds, ending 5 seconds
before the action's budget), and always on a Mac. An absent computer is read
the same way. The key never makes the action refuse (the action's own SIGTERM,
SIGINT and budget alarm still end it, as anywhere else), and without it the
answer is unchanged.

`system` tells a client whether root already verified the system card
(`linux-system-v1.sh`, kind `system`: packages, lingering and the user manager,
the owner relay, and for `claudlobby` the team account) for this account, so it
can go straight to the next unfinished step instead of asking for a check that
would change nothing. An ordinary account cannot inspect root's state, so the
host keeps the authority: the card's worker writes
`/var/lib/claudlobby-browser-system-settled/<uid>.json` (root-owned, mode 0644,
in a root-owned 0755 folder) only when a system request completed, and removes it
when the next system request is admitted, before any effect; a run that then
fails leaves none. A settled path that is not root's own folder (another owner, a
link, a file, or any mode bit beyond 0755 such as group or other write) refuses
that request (`unsafe_settled`) before any effect; root's own folder with a
narrower mode (0700, 0750) is set back to 0755 through its own descriptor. The note names `schema_version` 1, `kind` `system`, the
`request_id`, the card's own `artifact_sha256`, and the `account`, `uid`, `home`
and `node_key` it ran for, with `completed_at`. `system_leaf_sha256` names the
card's bytes the client would run (64 lowercase hex digits) and is read only
beside `ingress_node_key`. The answer is `settled` when the note is root's (a
regular, single-link file owned by root with mode exactly 0644, under
root-owned folders no one else can write), has exactly those keys, and names this
leaf, this account's uid, name and home, and this node, and the relay's
root-owned socket `/run/claudlobby-owner-<uid>.sock` is in place now, exactly as
the card leaves it. The answer is `optional` when all of that holds but the note
names an earlier leaf that the script's ledger (`linux_system_ledger.py`, which
`pack_linux_system.py` writes and copies in) lists as enough for this revision,
and `system_leaf_sha256` is the ledger's own leaf: running the newer card would
change something, but nothing this revision needs, so a client may offer it
rather than require it. A leaf change is required by default and empties the
ledger; it can be marked optional, with a reviewed reason, only when the
fingerprint of what core relies on from root is unchanged. Anything else is
`unsettled`: no note, another leaf (a newer card asks again), another
node, account or home, a note or folder that is not exactly root's, no relay
socket, anything that cannot be read, and always on a Mac. `settled` is root's
verification when its request completed, not a fresh inspection; the card's own
inspect still decides when it runs. It is read before `ingress`, writes nothing
and never refuses, and without the key the answer is unchanged. The note names
no Tailscale version, so a Tailscale update leaves it `settled`.

For a read-only progress view, send `"browser_status_version":2` with
`update-status`. This replaces `update` with `browser_status`, which is
`null` on an absent computer. On a recorded computer it contains the
[installer progress read](../fleet-update-lifecycle.md#private-installer-progress-read).
Keep `binding` private and render only `progress`. When no update exists
both fields are null. A client following an operation supplies
`expected_update` with its `request_id` and `target`. It can include
`attempt` and `entry_seq` together to require the same runner entry.
A missing or different pinned operation or entry returns `unavailable`.

Only an explicit unsupported-option diagnostic permits an older read.
In this case `browser_status` has version 1 and the same private binding.
Its reduced `progress` gives `kind`, `phase`, `maintenance` and `units`
from the record, with `state` and `worker` unknown, `automatic` false
and `next` set to `inspect`. This cannot satisfy a runner pin.
Discard stale advice on a changed binding, attempt or entry, or any
failed read. Neither version grants an action. Both request keys are
invalid on `update` and `update-continue`.

Without this opt-in, `update` in a status answer is `null` or the update record in the names a
client reads: `request_id`, `kind` (`update`, `start`, `first_team` or
`addition`), `phase`, `target`, `maintenance`, `dispatched`, `failed` and
`health_errors` (unit names only), then where the update is:

| Field | Values | Read from the record |
|---|---|---|
| `stage` | an updater stage (`authorize`, `observe-notice`, `retire-render`, `render`, `connectors`, `prepare`, `conversion-check`, `check-inputs`, `quiesce`, `quiet`, `publish`, `restore`), `other`, or `null` | `stage_error.stage`; `null` when there is no stage error |
| `units` | `{"done": n, "total": n}` or `null` | `consumers`: during `quiesce` the units whose `stop` is done, during `restore` those whose `restore` is done; a unit with a `restore_error` is not done. `null` in any other phase or with no units |
| `runner` | `none`, `pending`, `entered` or `finished` | `job_dispatch.state` |
| `pending_seconds`, `entered_seconds` | whole seconds, or `null` | the computer's clock less `job_clock.pending_at` / `job_clock.entered_at` |
| `outcome` | `finished`, `unfinished`, `refused` or `null` | `job_outcome.result`, only when its `attempt` is the current dispatch's |
| `waiting` | boolean | `runtime_wait` is present: the updater is waiting now for the runtime lock |
| `runtime_busy` | boolean | the latest `runtime_waits` row ended `refused` |
| `unhealthy_units` | count | the number of `health_errors` |
| `refused_edit` | boolean | `mission_refused`: a reviewed configuration edit (a team's settings, mission or projects) that the updater refused before it changed anything, so the computer stays on its last good install. The browser projection does not carry it, so a status read reads a `done`, failed record with no dispatch and no health errors again with `--full`, for at most 4 s and only when 8 s of its budget remain; a read again that is skipped, fails or names another request leaves it false |

Nothing here looks at the native job: a slow look never reads as stopped.
`failed` is true for a stage error, for `done` with health errors, for a
dispatch that `finished` before `done`, and for an `outcome` of `unfinished` or
`refused` before `done`. A `runner` that `entered` with no outcome is running,
however old it is; a hard stop of the job leaves it so. No field carries record
text, unit names beyond `health_errors`, or a credential, and a key in a shape
the script does not know reads as `null` or false and refuses nothing. Only a
client that asks with `bots_version` also gets the short names of the teams and
bots that a start or an update brings up: see
[Asking which bots are up](#asking-which-bots-are-up).

The updater's job writes those keys. Each dispatch saves `job_clock` with
`pending_at` and drops any earlier `job_outcome`; the job adds `entered_at` and
drops any earlier `job_outcome` when it enters the update, so a run again on
the same dispatch is judged by its own end. A job run that has shown it is the
job then saves, in one write with its dispatch `finished` when it entered,
`job_outcome`: `attempt`, `at` (epoch seconds) and `result` (`finished` when it
returned, `unfinished` when it entered and did not return, an interruption
included, `refused` when it was refused before entering). A process refused
before it has shown it is the job, and a record with no dispatch, get no
outcome; so `outcome` is `null` whenever there is no dispatch. The notice that
the update did not finish is sent even when that save fails.
The same write keeps why the run ended early, as `stage_error`, when no stage
has: its `stage` is then the phase the job was in, so `git`, `environment`,
`migrate` and `commit` read here as `other`. SIGTERM ends a run that way too,
and only a hard stop leaves it with no outcome.

The receipt is checked against its own
revision, never against one a client sent; the installed revision is whatever
the updater moved the checkout to. `setup` is `started` once the computer's
configuration is committed. A record is unfinished by core's rule: not `done`,
or `done` with health errors.

No action waits for the updater, rewrites the receipt or asks a card. Each runs
the installed launcher as `host update`, which goes round the maintenance
check, so all three answer while an update is in maintenance.

`update` runs `host update apply <target>`: forward only, from the receipt's
remote, on a started computer. The same target in flight is asked for again
and attaches or continues. Under its own lock the updater refuses, with exit 7
and before any dispatch, to apply a Preview or a prepared first team or
addition for that same target that no Launch dispatched; the script answers
that as `update_in_progress`. A Launch never takes this route. Its refusals are `installed_changed` (the installed
revision is not the one shown), `update_in_progress` (an unfinished record for
another target, or a team preparation that no Launch dispatched),
`already_current`, `needs_reset` (prepared but not started: an untouched
computer or one partway through its cards), `not_forward` (the target is not a
descendant of the installed revision), `edits_pending` (team files have edits
that are not in use yet) and `not_prepared`.

`edits_pending` is the updater's exit 10, and only for edits that it counted: no
new update was begun and no bot was stopped. `claudlobby config apply` on that
computer shows the edits and asks before it uses them. When a team file cannot
be read, nobody can tell whether there are edits, and the answer is
`unavailable`, as it is from an updater that does not know this exit.

`update-continue` runs `host update continue --expected-request <request_id>`.
The updater holds the same id under its own lock and exits 7, before any
dispatch, for a Preview, a prepared first team or a prepared addition that no
Launch dispatched; only its Launch dispatches it. A start (dispatched or not),
an ordinary update and any dispatched record are continued, a `done` record
with health errors included. Its refusals are `no_such_request`,
`nothing_to_continue`, `not_continuable` and `not_prepared`. Without the flag
`host update continue` is unchanged.

Asked with `closed_version`, `update` and `update-continue` have one more refusal, `closed`:
see [Asking about an update that closed itself](#asking-about-an-update-that-closed-itself).

All three actions return `existing_installation` (exit 4) if the account finds
a different `claudlobby` executable on its PATH. The operator can inspect which
installation the account uses before attempting an update.

The other shared codes are `invalid_request` (exit 2) and `unavailable`
(exit 6). The latter covers the shell's own refusals (no
system Python, a Mac runtime that is not admitted), every check of the
installation itself (a changed identity or source, a
preparation in progress, an unusable prerequisite, an unsupported platform), a
record the updater cannot read, an updater that refuses or does not know the
flag, and a budget that runs out. A client reads `update-status` again after
any of them.

A team preparation is told by two keys of the update record: an
`initialization_scope` whose `manifests` list is not empty (a first team) and
`addition_scope` (an addition). `addition_scope` is part of this contract: the
phase that writes additions must use that key, or an undispatched addition
would read as an ordinary update and could be continued or applied. Its value
is `{"manifests": {<absolute fleet.yaml path>: <sha256 of the approved bytes>}}`;
the script reads only whether the key is present. An addition that stopped
before its preparation finished is never dispatched: until the next `update` (or team
start) clears it, `update-continue` refuses it like any undispatched team
preparation.
"Dispatched" means the record has `job_dispatch`.

What `update` installs is decided by its caller. The updater installs any
commit the caller names that is a fast-forward of the checkout and that the
receipt's remote serves; nothing checks that the commit is on a particular
branch. The client's pinned revision is the trust root, as it is for
`prepare`.

`update-continue` serves an unfinished record whatever happened to its approval
after dispatch: withdrawing an approval does not stop it, by design. The request
id it is held to proves only that the record has not been replaced since the
client read it; it is not proof that anyone approved it.

The three actions build a fresh environment: the guide script's four pinned
selectors (`CLAUDLOBBY_ROOT`, `CLAUDLOBBY_INSTALLATION`,
`CLAUDLOBBY_HOST_SYSTEM_YAML`, `CLAUDE_CONFIG_DIR`), so a render reads this
computer's own settings and keeps its lasting owner service; on Linux
`XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`, so the operator check and the
cutover reach the account's user manager; and never `PLANE_EMIT_DISABLED`. On
a Mac it is the managed runtime's environment without `PLANE_EMIT_DISABLED`,
plus the selectors. `prepare` and `status` keep their own. On Linux the system
Python is admitted by trust rather than bytes: a security update that replaces
`/usr/bin/python3.12` still reads `interpreter: same` while the receipt names
that path and the file is a regular executable owned by root, writable by
nobody else, in a root-owned `/usr/bin` that is not a link. Every action goes
on and the receipt keeps its digest. An interpreter that fails that trust is
refused `prerequisite_unusable` before anything is read. On a Mac the managed
Python keeps its byte pin, and a runtime replaced since preparation is refused
`identity_changed`. `update-status` answers either refusal as `unavailable`
(exit 6). So in practice the answer is `same` or a refusal;
`interpreter: changed` is only a defensive fallback.

### Asking for the details

Without `detail_version`, `update-status` answers `unavailable` for every
installation it cannot use. Setup sends `"detail_version":1` (never beside
`browser_status_version`) to learn what stands there and what comes next. The
answers above stay as they are and gain `fault` and `left_off`, and three more
states answer with exit 0. In those, every key of a finished installation is
null.

- `incomplete`: an install was cut off. `recorded_revision` is its version, and `relation`
  compares it with `compare_revision`; both are null when it stopped before it noted one. It
  has passed the checks `prepare` makes of what is there. Next, with `same` or null, `prepare`
  goes on; with `other` it refuses this version.
- `busy`: an install or another setup step is at work. Look again.
- `blocked`: what is there cannot be used, or an install that was cut off cannot go on.
  `fault` says why.

After `incomplete` with `other`, and after `blocked`, the client asks [`start-again-status`](#starting-again-on-a-computer-that-never-started)
before it says anything: a removal that was cut off reads here as `blocked` with `unknown_content`, and
only `start-again-status` says `eligible` for it.

`fault` is one of:

- `identity_changed`: a part of the install is missing or not as setup left it.
- `source_mismatch`: the copy of Claudlobby's source is missing or changed.
- `source_locked`: Git left a lock or a part-written file in that copy. It is at work, or
  was cut off. If it is still there on a later look, somebody has to look at it.
- `unknown_content`: something is in setup's folder that setup did not put there, cannot
  read, or finds with other permissions.
- `home_folders`: the account's home, `.local` or `.local/share` is a link, belongs to
  somebody else, or can be written by others.
- `account_changed`: the account is not the one the client named, or not an ordinary one.
- `unsupported_platform`, `prerequisite_missing`, `prerequisite_unusable`: the system, or
  its Git or Python.

`left_off` is `true` when a start or an update was written down, was never
handed to the updater, and nobody is handing it over now: the updater's lock is
free, and a second read still finds it so. `update-continue` with its
`request_id` goes on with it. It is `false` in every other case (a team
preparation too, which only its own Launch hands over) and null where nothing
is installed or the lock cannot be read.

With `ingress_node_key` the answer also has `ingress_in_way`: what the root
card would refuse to replace when `ingress` is `differs`.

- `older_address`: this account's own route under another name of this computer, alone or beside today's.
- `another_account`: the route of a Claudlobby in another account.
- `another_program`: anything else on port 443, or a Tailscale Serve that somebody runs
  by hand, on any port.
- `funnel`: the address is open to the internet.
- `tailscale`: Tailscale isn't running, is too old, gives no certificates, or this is
  another node than the one named.

It is null when nothing is in the way or it cannot be told. A `busy` or
`blocked` answer has none of `system`, `ingress` and `ingress_in_way`. A read
that fails or runs out of time, a foreign `claudlobby` on the PATH and the shell's own refusals
answer as they do without the key. `detail_version` grants nothing, and the
actions check everything again themselves.

### Asking about an update that closed itself

The updater [closes an update](../fleet-update-lifecycle.md#a-refused-update) that was refused while
it was being prepared, or whose wait for the bots ran out. Nothing was stopped for it, and the update
before it is on record again. So without more, `update-status` shows that older one, finished,
`update` answers `unavailable` and `update-continue` answers `no_such_request`.

A client that sends `"closed_version":1` with any of the three is told (never beside
`browser_status_version`). Without the key every answer is unchanged.

- `update-status` gains `closed`: null, or an object with these fields.
  - `request_id` and `target`: the update that was closed.
  - `kind`: `update`, or `addition` for an added team or bot.
  - `why`: `refused` while it was being prepared, or `timed_out` when its wait for the bots ran out.
    Three refusals have their own word:
    - `needs_yes`: only a person at a terminal of the computer can say yes to it, and nobody has. It
      would change something for a bot, or the last update there kept no list of the computer's own
      files, so nobody can say whether one changed. `claudlobby host update apply` shows it and asks.
    - `account_changed`: the settings of the bots' Claude account are not as they were published.
    - `files_changed`: another local file isn't, such as `~/.gitconfig` or a team's own library.
      When both changed, it is `account_changed`.
  - `at`: when it was closed, in epoch seconds.
- `update` answers `closed` (exit 4) when an update to that commit closed itself during this call and
  no new one is on record. `update-status` then says which one it was.
- `update-continue` answers `closed` (exit 4) for a `request_id` that was closed, by itself or by a
  person.

`closed` is there until another update is asked for, as in `host update status`. It's null for an
update that a person closed and while an update is unfinished. A note of the updater's that can't be
read is left out, and the next older one for the same update on record counts, if there is one. The
reason in words can be long and is about files of this computer, so it isn't in the answer:
`claudlobby host update status` says it there.

A read pinned with `expected_update` answers `unavailable` once its update has closed. The client then
asks `update-status` with `closed_version` and compares `request_id`. The key grants nothing.

### Asking which bots are up

`units` counts every service and timer of a start or an update together, so it can't say "1 of 3 bots is
up". A client that sends `"bots_version":1` with `update-status` is told of each bot (never beside
`browser_status_version`, and `update` and `update-continue` refuse the key). Without the key every
answer is unchanged.

`update` then has one more key, `bots`, beside `units`. Where `update` is null, there is none. `bots` is
null or a list, and null means "can't tell", never "no bot is up":

- in every phase before the computer brings its bots up, which is every phase before `restore`;
- when the record doesn't say which of its units are bots, or what they are called, or when one bot's
  name is not of the form below (a `-` or `_` first, or more than 64 characters): the list is whole or it
  is not given;
- when the updater on the computer is older than this list. The list is the installed updater's own, and
  the script makes none from a record that it reads whole;
- when the answer has no room for it (below).

Otherwise it is a list of `{"fleet": …, "bot": …, "state": …}`, one for each bot that this start or update
is to have running:

- `fleet` and `bot` are the team's and the bot's own short names, each up to 64 letters, digits, `-` and
  `_`. No name that a person gave is read for this answer: a page maps them with the names that the
  start's card shows beside the short ones.
- `state` is `up`, `not_yet` or `failed`.
  - `up`: the update started the bot, or found it already started, and saw it ready. Its `restore` is
    done and it has no `restore_error`, which is the rule that `units` counts by.
  - `failed`: it has a `restore_error`. Once the update is `done`, `health_errors` names its unit.
  - `not_yet`: neither.
- The list is in the order in which the computer takes the bots. On Linux each bot's service waits a few
  seconds longer than the one before it, a team's leads first, and the bots are watched in that order.
  On a Mac no service waits, and the order is that of the services' names.
- Not in the list: a bot that was stopped before and stays stopped, a bot that somebody asked to stop
  while the update ran (it is in the list until its turn comes), a bot that the update leaves running,
  and every unit that is no bot. An empty list means that this start or update brings no bot up, as a
  computer's own first start.

"1 of 3" is the number of `up` over the length of the list.

`up` is the update's own proof from the moment it wrote the bot down, not a look at the bot now. A bot
that went down afterwards still reads `up`, and a finished update keeps its list as it ended until
another one is on record. So a page goes by `presence` as soon as it can read it, and by this list only
until then. The updater writes each bot down when its turn ends: when it has seen the bot ready or has
given up on it. A bot that is ready before one ahead of it reads `not_yet` until that one's turn has
ended, so the count can stand still and then rise by several between two looks.

The list takes the room that the rest of the answer leaves of its 8192 bytes. An answer that would be
longer with it has `"bots":null` and is otherwise the same, so the key costs an answer at most 12 bytes.
Each bot takes 40 bytes and its two names. A restore's answer has about 800 bytes without the list, and
each unit in `health_errors` adds its name: 64 bots fit while a team's and a bot's name have 73
characters together or fewer, 43 bots with the longest names, and over 100 with names of 12
characters. The updater leaves a list out of its own read when it is longer than 8192 bytes by itself,
or when that read would pass its own limit with it. `bots_version` grants nothing.

### Tailscale releases

Every reader of the system `tailscaled` admits the same releases, from one
source, `claudlobby/plane/native_versions.py`: the root card
(`linux-system-v1.sh`, which seals the file as its own module), the ingress read
above (`host-install-v1.sh`, which embeds the file byte for byte between fixed
markers, written by `pack_linux_system.py` and held to the file by a test), and
the socket reader sealed beside it (`plane/workspace_entry_preflight.py`, which
only the root script's retired publish phases and the canary below run). A release is admitted when the status
`Version` is a well-formed official build stamp,
`<major>.<minor>.<patch>-t<hash>-g<hash>` (lowercase hex, 9 to 40 digits each),
at or above the minimum, `1.104.7`. A stable build made from a release-branch
commit that has no patch tag yet also carries one change count,
`<major>.<minor>.<patch>-<count>-t<hash>-g<hash>`: 1 to 4 digits with no leading
zero, never part of the release found or of the comparison with the minimum.
Unstable-track builds (an odd minor) at or
above the minimum are admitted on purpose, as official builds; the canary below
qualifies stable releases only. The stamp is a compatibility gate, not proof
of the daemon: the daemon's identity (a root peer, its `/proc` executable named
`tailscaled` under root-owned folders; the binary's hash and file identity are
recorded at inspect and compared at apply, not pinned to any release), the LocalAPI
allow-list, the bounded answer shapes and the serve-config ETag compare-and-set
are checked as before, each failing closed with its own code. Users are never
asked to pin, hold or downgrade Tailscale, and setup never installs or upgrades
`tailscaled`.

Below the minimum, or for anything that is not an official stamp, the root
card refuses `native_version_unqualified` and its answer adds two validated
tokens, the release found and the minimum, never the daemon's own text:

```json
{"code":"native_version_unqualified","found":"1.98.0","minimum":"1.104.7","schema_version":1,"state":"refused"}
```

`found` is `unrecognized` when the `Version` is not an official stamp. Every
other refusal keeps its three keys. For a release below the minimum the fix to
show is "update Tailscale" (`sudo tailscale update`), never a downgrade; for
`unrecognized` it is "install Tailscale from tailscale.com's packages". A
client must accept the two extra keys on this refusal only (the website's
transport decoder needs that change in the same pin bump as this leaf). The ingress read answers
`differs` and the sealed socket reader refuses `native_version_unqualified` (code only)
for the same releases. After a Tailscale update to a release at or above the
minimum, with `tailscaled` restarted from a new binary, the card's status still
reports `context_continuity_observed` as true and the reconcile of an uncertain
ingress request still counts it as the same context: both compare the binding
without the daemon and the version. The account, the node key and the profile
are still enforced by the binding itself, and the DNS name, machine and profile
digest still count.

A weekly canary, `.github/workflows/tailscale-canary.yml`, installs the newest
stable Tailscale with its own installer on a fresh Ubuntu 24.04 runner and runs
`harness/tailscale-canary.py` against the real daemon, as root through the
sealed card's own LocalAPI door and as an ordinary account through the sealed
socket reader: the release is admitted, `status` keeps its `BackendState` and `TUN`,
`profiles/current` is an object, and `serve-config` answers with an ETag and a
config the reader's schema accepts. The runner is not signed in, so what needs a
signed-in node (`Running`, `Self`, `CertDomains`, `CapMap`, a serve-config POST)
is not checked. A scheduled failure opens, or comments on, an issue labelled
`tailscale-canary`; the fix is a core change or, as a last resort, a temporary
maximum in `native_versions.py`.

## Starting again on a computer that never started

`host-install-v1.sh` has two more actions for a computer that was prepared (and
may have had setup cards approved) but never started. A start of the computer that didn't
finish well counts too: one that was cut off before the updater got it, and, on Linux, one that the
updater got and that failed or stopped. They take the same request line as `prepare` and `status`: `schema_version` 1,
`source_revision` (the pin the client wants) and `expected_uid`. They delete
files on the person's computer, so they refuse by default. Each answer is one
canonical line of at most 8192 bytes.

| Action | Operation | Answer |
|---|---|---|
| `start-again-status` | `host-start-again-status-v1` | `state` `eligible` (`next` `start_again`), `absent` (`next` `prepare`), or a refusal |
| `start-again` | `host-start-again-v1` | `state` `removed` (`next` `prepare`), `absent`, or a refusal |

A refusal is `state` `refused` with a `code` (exit 4), or `state` `busy` with
`preparation_in_progress` (exit 4). A malformed request is `invalid_request`
(exit 2). Anything not listed here is `state` `unavailable`, `code` `unavailable`
(exit 6), and the client reads `start-again-status` again. Codes: `account_changed`
(the account, or on a Mac the admitted runtime, is not this installer's),
`already_current` (a finished install at the requested revision: nothing to clear;
one that was cut off there is cleared like any other), `identity_changed` (the receipt, `installation.json` or the checkout's
commit is not what this installer wrote), `started` (a sign that a start went further, below),
`in_use` (a lock is held: a launcher, an update, the owner connection, Preview or a
Claude sign-in), `unknown_content` (a name, kind, owner, mode or device the installer
does not write, a link where a folder belongs, or a changed device), `team_files`
(`data/local` or `data/fleet.yaml` is there and nothing else says that anything
started: a team somebody wrote, which is theirs to move) and
`first_team_not_empty` (`~/claudfather-projects/first-team` holds something, which
the next guide would refuse). Nothing is removed on any refusal.

The checks run in this order, under the locks. The account check; then a look for an
unfinished `start-again/` folder, first, because after `install/` has moved nothing
else shows the computer was prepared (a family folder with neither is `absent`; one
holding other content but no `install/` is `unknown_content`). Then, in order,
`install/preparation.lock` (the preparation), `data/state/runtime-use.lock`,
`update.lock` (when it exists), `owner/owner.sock.lock`, `setup-preview.lock`,
`provider-signin.lock`, `owner/owner.sock.guide` and `data/.env.lock` (services of a
start that the updater got may hold the first and the third while they work: `start-again` takes those two
after it stopped them). These locks are opened without the preparation lock's empty-file
rule, because some hold bytes. Then: the receipt (every binding field except the
revision, the Linux interpreter digest exempt, `installation.json` exact, the checkout's
`HEAD` equal to the receipt's revision; a preparation that stopped before it finished
may lack or part-have its checkout and environment); the never-started list; the units
folder; the first-team folder; and the exact content list. The never-started list is
`data/runtime`, and in `data/state` `config.json`, `selected-release.json`,
`update.json`, `update-work`, `releases`, `activations`, `migrations`, `config-plans`,
`restored-backup*`, `setup-finish-*` and `plane/plane.db*`; the updater's job definition
in `install/bin`; any systemd unit file (a name beginning `claudlobby`, or ending in a unit
suffix) on Linux; a LaunchAgent named `com.claudlobby.*` or `claudlobby-*` on a Mac. Team
files come after these.

`update.json` and `update-work` are no such sign while the record is the computer's own start, not
yet handed over: its `initialization_scope` names no team file, it has no `addition_scope`,
`conversion_scope` or `mission_edit`, its phase is `prepare` or `quiesce` with nothing stopped and
nothing committed, `job_dispatch` and `updater_job` are null, and it names this installation. Nor is
`update-work` alone: a start makes it before it writes its record. Nothing of such a start was
installed or began to run, and both go with the rest. On Linux the updater's job file is put in place just
before the record names it: with exactly the content the updater writes, in `install/bin` or the units folder,
it is such a start's own too, and is removed as below.

On Linux a start that the updater got is no such sign either, when its record says the same about teams and names
its units: the updater's job (`updater_job`) and each of its `consumers`, with the digest of each file. Then
`data/runtime`, `config.json`, `plane.db*` and those unit files are its own. It is still `started` when

- the record says `done` with no `health_errors`: that start finished well, and only then does the updater put in
  the unit of `update-restart-notice`, which the record doesn't name;
- a unit file is there that the record doesn't name, or one of them holds something else than the record says;
- systemd has one of the named units from another file, or with a drop-in;
- `data/runtime/bots` is there, or any other sign from the list above.

A record of any other kind, or one that can't be read, is `started`. So is every start that the updater got on a Mac.

While the updater works on such a start the answer is `in_use`, for the look too: its lock is held, its job runs
(anything but `inactive` or `failed`), or the job was asked for and has not looked at the record yet
(`job_dispatch` `pending` with no error or outcome of a run; else only a restart of the computer ends that, as in
the team read's `launching`). The job's
unit has no time limit of its own. After a restart it doesn't come back by itself.

For such a start `start-again` first runs every check, then stops the named units and takes the two locks their
services may hold. If something else holds one, the answer is `in_use`. Then it disables the units, deletes their
files, has systemd read its folder again, and goes on with the removal below. When systemd doesn't answer, or a unit
doesn't stop, the answer is `unavailable`. On a refusal before the first file is deleted it starts again those that
ran, as far as systemd does it. After an `unavailable`, or when the answer was lost, only another `start-again` goes
on, never `update-continue`: services may be stopped that it wouldn't start. `start-again-status` only asks systemd
what it has.

The
content list names, for each folder, every file this product writes there, including the
leftovers a crash can leave (`.update-*`, `.installation-*`, `.launcher-*`, `.host-uid.*.tmp`,
`.owner-access-*`, `.env.tmp-claudlobby-*`, `owner.sock.guide-stop`, `.owner-policy-*`, `.claude-stage-*`, a sign-in attempt's folder);
`src`, `env`, `staging`, `provider-profile` and `update-work` are owned trees, checked only for kinds,
owner and device. So are `data/state` and `data/runtime` of a start that the updater got, where its services write. Two of the files a person may write in are read as well, and somebody's own
text in them answers `unknown_content`: `data/.env` may hold nothing but the Claude sign-in that
setup saves, and the checkout of a finished install may have no edits and no added files. Removal then moves `data`, `staging`, `provider-profile`,
`provider-bin`, `host-policy` and last `install` into `family/start-again`, syncs, and deletes
with a walk that never follows a link and refuses to cross a device. Every lock is held
through the last rename. A second press finishes an interrupted removal, or runs every check
again if `install/` is still in place.

**What a page says.** For a first start that didn't finish, `update-status` answers `recorded`. If that start is of
the page's own version, `update-continue` comes first ("Try again"). If it is of another version, the page asks
`start-again-status` straight away and never sends `update-continue`: a removal that stopped halfway can't be told
from a failed start on another page or device. `left_off` alone doesn't say what that answers. On `eligible` it
offers to set the computer up again, and says that the approvals and the saved Claude sign-in go with it. If that
ends without an answer or with `unavailable`, it offers only the same press again. On `started` there is no way to
do that from the page yet. Say: "Something on this computer shows that a start was made here, so it can't be set up again from here yet."

What is kept: the first-team folder, every unit but those of such a start, the Mac `runtime/` (Mac only), and on Linux the
team account, linger, System tools, the Serve route and root receipts.

`start-again-status` writes nothing and takes no lock exclusively. It holds the preparation
lock shared, and probes each other lock shared for an instant. A launcher takes
`runtime-use.lock` shared, so a probe never disturbs it, but the status cannot see a running
launcher: only `start-again`, which takes that lock exclusively, does. What a probe can disturb,
for that instant, is a process that takes a lock exclusively without retrying: an owner server
("already has a running server") and Launch ("another update is running"). Preview and the
sign-in lease retry 50 times at 10 ms. `start-again` creates no file: a missing `update.lock`
is skipped, and a refusal leaves every file as it was (`in_use` can come after services were stopped and started again). The updater command makes that file
without the runtime lock; one that is run by hand in the middle of a removal leaves an empty
`data/state/update.lock`, which later answers `unknown_content`.

The carrier must give `start-again` a long budget of at least 130 seconds (the installer's own
is 120); the default 20 seconds would cut a slow delete. That is safe, since a second press
finishes it. `start-again-status` fits the short budget (the installer's own is 15 seconds).

On a Mac, the guide holds no lock between its operations: close other setup tabs before
pressing Start again. When the managed runtime is not admitted the shell answers `unavailable`
(exit 6) for these actions, not `runtime_not_admitted`; a pin that changes the Mac runtime
descriptor therefore makes them unreachable on a Mac, which is out of scope here. Update
operations remain Linux only. The website carrier must admit the two actions on both systems,
with the Mac request shape and the `/bin/` prefix; that is future work. Until then they are
inert.

## Launch

The updater cannot advance while any process still holds a runtime reader. The
website stops admitting sibling operations, cancels each active one (a live
sign-in conversation included), and waits for its `end` and process exit before
sending `setup-launch`. A wait that runs out is not a completed drain and does
not permit Launch. The launch
operation returns the original receipt and exits. The guide observes that
retained original Launch, returns `launch_handoff` and exits. A lost reply is
unknown; recovery inspects the original tuple and never sends Launch again.

## Saved references

A saved reference may carry a `transport` field.

| `transport` | Meaning |
|---|---|
| absent | A historical reference: HTTPS, as before |
| `"mac_openssh"` | An SSH computer; reopening needs a fresh authenticated connection |
| anything else | Refused |

The `endpoint_origin` stays the logical authority key in both cases. For an SSH
computer it is not a claim that HTTPS is reachable. A client reaches an SSH
reference only through this carrier and never fetches its origin. A reference
that gains or loses its transport is not the same reference. Passwords, handles
and bearer tokens are never part of a saved reference.
