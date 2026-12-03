# Local host workspace approval

A workspace binding records the paired Tailscale owner's approval for one
workspace on this host. The connected read service checks the binding when
issuing a session and serving reads. Direct owner access and fleet action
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
the nonce is stored only as a digest. At most 32 pending challenges are retained.

Confirmation accepts the code with hidden terminal input, displays the exact
host, native principal, owner revision, issuer, stable application user UUID,
workspace UUID, operational origin and UTC expiry, plus the retained previous
binding state, revision and generation, then requires BIND-WORKSPACE.
It compares the complete immutable preview, including the previous binding
snapshot, again under the existing authority write transaction. It checks the
final write timestamp against the challenge/proposal validity interval without
verifier leeway, then atomically consumes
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
pending workspace proposals. Reapproval creates a new generation. Direct owner
sessions, action grants and running fleets are unaffected.

Removing the saved computer from the website removes its entry from the
workspace list. An existing connected session can still read the host.
To end that workspace's access immediately, use the local revoke command
above. [Connected reads and revocation](owner-connected-read.md#canonical-reads-and-loss)


## Optional HTTP bootstrap precursor

The foreground owner server accepts `--workspace-issuer` and
`--workspace-origin` together as exact fixed HTTPS origins. Its bootstrap
routes accept POST and OPTIONS at `/api/owner/workspace/challenge` and
`/api/owner/workspace/stage`. Startup checks the optional schema and dependencies
without initializing them or fetching keys. Direct lifecycle, cookies, reads
and actions keep their original Origin boundary. No ambient configuration is used.

The operational caller omits host credentials; these routes reject Cookie and
Authorization and require exact configured operational Origin, host, JSON and
intent. Their finite preflight allows only POST, Content-Type and
X-Claudlobby-Owner. Native contained Serve/WhoIs identity must be the current
paired owner; Origin is not identity. Headers/errors are private/no-store and
never expose assertion, private paths or exception details. Local confirmation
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

The connected Plane document requests a signed host assertion from the website
and stages it directly on the selected host. Local owner approval precedes
session issuance. Browser local-network consent and native Tailscale ingress
require a check on a real device. [First-use workspace approval](owner-connected-read.md#first-use-workspace-approval-in-the-connected-document)

## Reading through a workspace connector

On a paired host with an approved website workspace and a bound recorder, the
owner can grant a tagged Tailscale node access to Rooms and Tasks. In the host
terminal, run the command below and confirm the displayed node, account and
workspace.

```sh
claudlobby --root DATA_ROOT host owner allow-workspace-connector --node-id STABLE_NODE_ID
```

The host checks the peer's stable node ID through Tailscale WhoIs on its private
Serve connection. Each read session also requires fresh signed proof for the
account and workspace on the current binding. To extend a read session, the
client supplies its current token as `replace_token` with the next signed
assertion. The host retires that token as it issues the replacement. Other
tabs retain their sessions. A grant on one host applies only to that host.

Run `claudlobby --root DATA_ROOT host owner revoke-workspace-connector` to
end connector access, including outstanding credentials. Replacing the node
also retires its previous credentials. Sending messages, changing the team and
managing the host still require the existing human access paths.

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
proposal reads the relay as `partial` and writes only the missing file. If the
files were written but never loaded, the next run reloads the manager before it
enables the socket. A unit file that is not exactly the one System tools writes
is never completed or replaced (`relay_custom`). After the reload and before
enabling the socket, System tools checks the units as the manager loaded them,
so a drop-in or another fragment is never started.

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
observed still refuses (`prior_operation_uncertain`). A restart of the Tailscale
daemon does not stop the earlier request's route from being recognised. Status
reports the observation as `reconciled`.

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

### Separate read entry for an approved workspace

The foreground command `claudlobby host owner serve-workspace-read-entry --config /absolute/entry.json --socket /absolute/entry.sock` starts the entry on a Unix socket in an existing owner-only directory. The approved TLS ingress must preserve the exact public Host. The entry runs on a separate tagged Tailscale node that the private computer has approved with `host owner allow-workspace-connector`. The private owner service verifies the actual tagged peer with native WhoIs.

The owner-only JSON file uses mode `0600` and requires `issuer`, `subject`, `workspace_id`, `reference_id`, `revision`, `operational_origin`, `entry_origin`, `private_origin`, `host_uid`, and `binding_generation`. Set `private_origin` to the exact approved private Tailscale HTTPS origin and `binding_generation` to the current host binding. The entry verifies the signed website ticket against the saved reference and the website validates its current context when issuing the ticket. The host verifies its own binding before accepting a challenge or read.

The exact Plane origin can preflight the canonical connected read routes. It presents its short-lived website ticket in `X-Claudlobby-Workspace-Access` and retains the host bearer in `Authorization` for routes that require a host session. The entry forwards challenge, issue, status, logout, and the canonical reads, including SSE. Session refresh uses a fresh website assertion with the existing `issue` replacement contract.

When the read entry shares the owner's Linux computer, set the optional `connector_socket` in its private JSON configuration to the absolute LocalAPI socket of the separately approved, tagged daemon. Protect the socket's directory so only the intended local service identity and administrator can access it. The entry asks that daemon to dial the configured private host, then verifies the host's HTTPS certificate. A failed daemon dial stops the request.

### Install a dedicated application holder

Reserve one non-login Linux account and private service group for the existing workspace connector and read-entry units. Give neither identity to a shell, another job, the legacy LocalAPI guide, or an independent profile manager. The application administrator must control the whole installation, including unit overrides and the package executable.

From a trusted, administrator-owned Claudlobby package, the application installer calls `provision_installed_holder` in `claudlobby.preinstall.workspace_holder_provisioning` as root with the reserved account, exact issuer, opaque owner and workspace IDs, Plane origin and entry origin. Use an isolated administrator-owned Python environment. The fixed manifest contains deployment identity and state-directory provenance. Keep provider credentials out of it. First provisioning requires inactive services and empty state. Repeating the same scope preserves its existing state.

An interrupted install with `/etc/claudlobby/.workspace-holder.pending` can resume using the original account and workspace scope. To abandon that pending scope, keep both units stopped. The administrator must verify that the published manifest is absent and the pending record identifies the same empty state directory and its expected owner. Preserve the pending record and that empty directory together under administrator custody before provisioning the new scope. If the record or state cannot be verified, use a fresh dedicated installation.

Call `installed_holder_unit_plan` from the same installer with the absolute executable from the administrator-owned Claudlobby install with `[plane-ui]`. Install the two returned unit files and their read-entry drop-in as root, refusing conflicting files or other overrides of those services. The drop-in selects the private manifest and the existing entry socket. Load the effective units before starting them. The approved deployment routes its existing TLS ingress to the signed read-entry socket alone and preserves the exact configured Host. The member's LocalAPI socket and state stay exclusive to the dedicated service account.
