### Added — Owner operations over a Mac SSH connection (source only)

A managed Mac has no admitted HTTPS owner door, so the browser can now carry
owner operations over the SSH connection the person already authenticated. The
guide prelude gains a closed `api` mode that runs `host owner api --stdio`: one
typed operation per process, with acknowledged chunks and an `end` frame sent
only after the operation has drained. Cancelling before any response ends
normally with exit 0. The caller's identity comes from the server's own
`SSH_CONNECTION`, captured before the environment is replaced and resolved
through the same Tailscale realm and WhoIs checks as the HTTPS door; no frame or
header selects it.

On such a Mac the typed guide runs without a listener or an owner service. Its
directory approval also creates one private settings file that leaves the owner
connection service unenrolled; an existing file is never replaced or repaired.

Saved computer references may carry `transport`. An absent field is the
historical HTTPS reference, `mac_openssh` is an SSH computer, and any other
value is refused. The Plane UI never fetches an SSH computer over HTTPS.

Provider sign-in has its own profile, `owner-signin-v1`: one process keeps one
policy app and one attempt for a bounded conversation. Begin is the first call;
status, code and cancel follow as numbered `call` frames, each checked afresh by
the same policy route and answered by one `reply` holding the whole response. A
reply is a receipt for one call only. `end` still means the complete drain,
including the joined sign-in worker, and is sent once. A conversation lasts at
most 630 seconds, with 20 seconds observed per call and 45 seconds idle; an
expired bound starts the drain and is not proof that anything stopped. Ordinary
one-operation processes still refuse begin, code and cancel, and still read
status. This is checked with synthetic fixtures only: a real sign-in over SSH,
real Remote Login, source-address and principal behavior on a Mac have not been
observed. Linux and HTTPS behavior is unchanged.

The `api` prelude mode admits the exact current installed source after an
ordinary source advance without a finish tuple, keeping the original preparation
binding and source verification. `end` now waits for successful lifespan
shutdown, and a returned handler without a complete final body (or an explicit
cancel) is refused as `response_incomplete` instead of ending normally. An explicit caller cancel stays
cancelled even after the final body, and a component shutdown failure neither
replaces an earlier failure (an incomplete response included) nor skips the
remaining drains or the control-reader join.

A call is now admitted only after the final byte of the previous reply is
written and committed, so a call read while a reply is blocked or partly written
is refused as `invalid_request` and never promoted, whatever the timing (input
reads and the final write share one short-step I/O owner; no lock-time threshold).
Begin waits for the renewal actually in flight, the guided panel survives the
confirmed pre-begin renewal, and provider-required Preview/Launch need a matching
connected attempt. The setup panel follows the original
sign-in attempt with one serialized status check about every two seconds, holds
Preview and Launch while it is open, and the connected client holds session
renewal (renewing first only when the session would end inside the attempt)
until the attempt reaches a terminal result or the connection ends. Test-owned
gates and threads in the SSH API tests are now released and joined on failure.

Under output backpressure the sign-in reply writer uses nonblocking steps, so a
peer that stops reading cannot hold the carrier's I/O owner. A cancel or lost
channel halts the reply write, starts the full drain and joins the writer; a
truncated replies never produce a successful `end`; cancellation during delivery is incomplete and earlier carrier errors remain preserved.

### Fixed — pending computer connections and unconfirmed team actions

Computer cards show Connecting or Checking connection while that operation is pending, then restore its actual result. When team actions cannot be confirmed, the workspace explains possible temporary, compatibility or historical-team causes and points to connection and action-access checks without assuming an approval is missing.

### Fixed — inventory the running user manager search paths (#2889)

- **Native startup inventories the running user manager search paths.** Scrubbed operator shells and native updater jobs now use the same systemd UnitPath instead of deriving conflicting paths from their XDG environments; unavailable or malformed observations refuse.

### Fixed — verify paired services when restoring new timers (#2889)

New systemd timers verify their declared service alongside the timer during restoration. First-fleet startup can finish this ownership check without losing the paired service from its selected inventory; missing, foreign or mismatched bindings still refuse.

### Fixed — keep implementation and review in one open task

Fleet-ops, dispatch guidance and `assignment complete --help` now state that completion closes the whole task. Intermediate implementation and review report progress; the manager reassigns the same open task through review and completes it only after verifying the reviewed outcome. Task lifecycle behavior is unchanged.

### Changed — distinguish summary timeout boundaries

Summary diagnostics distinguish a computer query-budget response from the browser read deadline using existing typed evidence. Unknown or conflicting signals remain unidentified; opening the disclosure does not retry the summary or change connection and action access.

### Added — Exact scoped recorder and health job stop
- Add operator-only exact job de-enrollment for the recorder and three health job shapes with native-owned child lifetimes. Preserve generated/configuration history and absent enrollment across updates; refuse the shipped detached keepalive shape and uncertain ownership, effective policy or quiescence. Native Mac/Linux teardown remains a separate qualification gate.

### Added — summary timeout diagnostics show the active overview phase

When an overview read reaches its existing server query budget, its handled timeout can carry a static phase or statement label, bounded request and phase elapsed times, and a bounded SQLite progress callback count. The existing collapsed Summary diagnostics disclosure shows these fields only for an unambiguous server timeout; closing owner admission still wins. The fields contain no SQL, parameters, rows or host identifiers, make no additional read or retry, and do not isolate SQL cost or diagnose other endpoints. Seeing them on a connected computer requires the updated backend to be loaded and the matching UI to be published.

### Fixed — custom default account selection

Generated bot.conf now selects a custom fleet default account directory, using the same expanded and quoted path as account settings composition. Conventional ~/.claude defaults retain implicit behavior, and explicit bot environment overrides keep their precedence.

### Fixed — Accept native KeepAlive recorder cleanup witnesses

Recognize the observed launchd `keepalive` property when checking owned job children, so a committed KeepAlive recorder can reach the public stop flow. Unknown, duplicate and abandoning child-policy tokens still refuse; configuration, native ownership and teardown checks are unchanged. Hold original native definition and enablement-link descriptors through shutdown, so same-byte replacements cannot be mistaken for owned nodes after inode reuse.

### Added — Local first-team setup without a repository connection
- Offer a locally approved existing-project first-team template without GitHub or MCP access, retaining managed preview/launch/recovery and explicit native/provider approval gates. Repository setup remains compatible; native/browser local-template qualification is pending.

### Fixed — Resolve managed source for isolated Darwin job cleanup

Bind the child-policy reader to the selected package source before its isolated Python import. Managed Git installations can then perform the existing fail-closed job witness and public cleanup checks without requiring an editable core install or ambient Python paths.

### Fixed — Wait for macOS job unload after public supervision stop

Wait for the exact macOS job to unload after a successful public supervision stop before checking its remaining process and endpoint witnesses. Delayed unload is bounded; an unavailable observation or a job that remains loaded preserves the installed definition and reports an uncertain attempted stop.

### Fixed — Hand off browser setup and bind the approved Claude profile

Guided browser setup now drains its foreground owner and exits after retaining
the original Launch, releasing runtime readers before the updater cuts over.
The terminal prints original-operation status and reconnect commands without
repeating setup. Local-project approval can bind an explicit Claude account
directory, keeping provider startup and native session provenance on the same
profile while preserving existing repository and default-account behavior.

### Changed — Keep first-team setup connected

- Guided first-team setup can include an explicitly approved managed owner service, preserving the original launch receipt while the browser reconnects after the update handoff.
- Local-project team leads can turn an explicit delivered human request into the existing task, assignment and independent-review workflow. Startup goals remain planning context, and workers still wait for assignments.
- The public job-stop path supports stopping the managed owner service with its existing installation, native-unit and endpoint checks.

### Fixed — Preserve launch and message handoffs

- A browser Launch arriving immediately after the setup listener becomes ready now follows the same original-operation handoff, instead of being mistaken for a launch that predated the guide.
- Foreground owner serving recognizes the managed public launcher's exact root and installation context, verifies external operator ancestry, and retains call-local provenance for message send and original-receipt inspection. Generated or mismatched contexts remain refused; native admission and request recovery retain their existing checks.

### Added — Locally approved browser-mediated Claude sign-in

The connected first-team guide can run one explicitly approved, exact-artifact
Claude setup-token attempt on the selected host. It exposes a validated provider
link and private code entry, retains the original attempt without automatic
retry, and stores the token only in the host's private environment file.
Cancellation and interrupted attempts retain uncertainty. Existing private-token
setup and separate local message approval remain available.

After original Launch, the same guide releases its old runtime readers, waits
read-only for that exact update and reenters current source before optional local
messages-only approval. Skipping creates no new approval; interrupted or refused
effects retain their original recovery identity without automatic replay.

Exact supported public Claude artifacts installed with hard links are accepted
through held-descriptor hash and identity verification. Private credentials and
per-attempt executable copies retain their single-link requirement.
### Fixed — Local workspace approval recovery

The first-team guide identifies rejected workspace approval codes without asking
users to pair the owner again. It keeps local serving available for an explicit
RETRY with a new browser proposal, or CANCEL/EOF to stop. Retries preserve the
original owner and workspace binding, show the verified proposal again, and
recheck its validity in the authority transaction when BIND-WORKSPACE is entered.
No proposal, binding, provider attempt or launch is retried automatically.

### Changed — Reusable core workspace approval

Workspace binding now uses a shared read-only preview and explicit presenter
approval, with terminal rendering kept separate. Hidden codes, approval wording,
fresh-code retry and transaction checks remain intact. Owner or binding changes
during code entry now produce a specific conflict. This adds no command,
endpoint or authorization channel; a presenter does not authenticate its caller.

### Added — Passive preinstall host inventory

A standalone, package-owned POSIX `host-readiness-v1` payload reports bounded
OS/account facts and prerequisite executable presence without executing those
prerequisites. Python features, provider sign-in, Tailscale access and native
user-manager readiness remain explicitly unknown. It lives under `preinstall/`
because initial inventory cannot depend on installed runtime helpers; no SSH
transport, setup action or bot-runtime wiring is added.

### Changed — Ubuntu CI and website setup support

The test workflow runs on GitHub’s `ubuntu-latest` image. The release-branch
tests passed on Ubuntu 26.04. Website-led Linux installation checks for Ubuntu 24.04.

### Fixed — Bootstrap commit pin and recovery validation

Git preparation now requires an explicit full-commit ref to equal both its
resolved and retained revision before dependency or stable-entry effects. A
matching full-pin fetch can recover without another fetch; an unexpected commit
is refused with its existing receipt and files retained. An unresolved symbolic
ref is fetched from the explicitly bound remote instead of adopting an unbound
retained FETCH_HEAD. Once recorded, symbolic-ref resolutions remain frozen on
retry, including dependency-preparation recovery.
A receipt with no resolved revision but retained dependency or completion
progress now refuses before installation writes or Git access, preserving the
existing evidence instead of attempting a new resolution.

### Added — Fixed user preparation and retained status

A package-owned, bounded Ubuntu 24.04 regular-user payload prepares an exact
core commit and dependencies in private fixed account paths without activation.
Standalone status inspects matching retained preparation under the existing lock
without importing installed code or creating state. Foreign data, changed pins
and uncertain leftovers stop for inspection. Browser transport integration and
cold native qualification remain pending.

The exact public Linux x64 GNU Claude artifact is admitted for the existing
provider sign-in path; native Linux provider qualification remains pending.

### Added — Pairing before workspace preparation

An opt-in temporary pairing endpoint creates a challenge for a verified native
Tailscale principal without initializing workspace storage or issuing grants.
Its separate hidden foreground-server option preserves normal owner routes and
managed service commands. Browser guide integration and native proof remain pending.

### Added — Typed local owner guide over stdio

The first-team guide supports a hidden finite ASCII stdio profile for an
authenticated local SSH operator, with separate read-only status. Core-authored
proposals retain exact workspace objects and require session, sequence, digest
and expiry checks. Website login grants no host authority. The fixed Linux
profile uses account-database paths and separately approved directory effects.
If the reviewed Claude executable is genuinely missing, a separate Install
Claude proposal may download its exact public bytes into the fixed private
host directory. Existing canonical bytes are a read-only no-op. Unknown or
foreign results stop without an automatic or same-invocation retry; a later
clean missing target requires fresh explicit consent. Installation performs no
provider sign-in, model work or service start. Native ingress remains a prerequisite.

The guide preserves both temporary servers and existing authority transactions,
captures child diagnostics, and gives its foreground server an inherited
parent-liveness pipe. EOF, cancellation and parent death request normal drain.
After the original Launch it emits only the framed handoff and exits; an exact
healthy-DONE reopen may offer separate optional message approval. Browser
transport integration and native/provider/first-team qualification remain open.

The fixed guide environment retains only its admitted installation and data-root
selectors for uncached source resources. Typed interruption drains owned work and
reports an uncertain stopped outcome for inspection; interrupted provider install
never implies rollback or an automatic retry. Completion reopens require the
original tuple. Retained parent-directory checks allow unrelated activity while
preserving identity and create-only checks; buffered partial frames expire after
the existing five-second limit.

### Added — Bounded root preparation source candidate

A standalone Ubuntu 24 root bundle retains immutable, expiring proposals and
one-shot request receipts for fixed package prerequisites, separately approved
index refresh, selected-account lingering and independent private ingress CAS.
Native apt owns the transaction; a version3 pre-install verifier rejects exact
action/version/architecture drift. Existing root hooks and possible service
changes are disclosed, with local conffiles preserved. A fixed transient worker
retains boot/invocation identity across frontend disconnection; uncertain work is
never replayed or automatically repaired. Serve publication preserves other
routes and Funnel settings with the original nonempty ETag and whole afterstate
comparison. The root-native exception does not change bot supervision or the
mode-specific owner-socket defaults. Browser/root transport integration, native
apt/systemd/LocalAPI compatibility and cold-host proof remain unqualified gates;
this source candidate does not establish usable onboarding or host authority.

### Added — Managed Apple Silicon runtime candidate

A pure-stdlib managed runtime candidate supplies the fixed Python/Git/tmux/jq
profile on Apple Silicon macOS 15+, with account-derived paths, exact-artifact
readmission and original-request staging/discard. Installation, Git and native
environment source integrate that exact profile; owner/provider source uses it
with separate consents and adds no executable, sign-in or service authority.
Private HTTPS Unix Serve and a useful native first team remain unqualified; this
is not completed onboarding.

### Fixed — CI shell guards follow declared interpreters

The POSIX parse check now targets only preinstall scripts declaring `#!/bin/sh`,
while all shipped scripts retain the system Bash parse check. The Claude update
test checks `fleet_launch_path` output in a private HOME with an empty environment.

### Fixed — Deterministic shell ERR-trap test injection

The `start_daemon` failure test keeps its fake daemon from becoming ready, so
the injected first wait failure consistently exercises the intended caller.

### Fixed — browser Claude sign-in reaches its link with Claude 2.1.325 (#2999)

The private setup-token screen now accepts the terminal output of Claude 2.1.325: cursor save/restore, the scroll-region reset, an exact set of presentation-only private modes, unanswered terminal queries, the US-ASCII G0 designation and shift-in, and OSC 8 links with an `id` parameter. Before this, every connected sign-in at the pinned binary ended `needs_attention`/`unsupported_output` before showing a link.

### Docs — workspace approval and ending access

Describe how the website, Plane and host handle workspace approval and how a
local owner ends an existing workspace session after removing a saved computer.

### Fixed — Reconnect after workspace approval

When a computer refuses a workspace connection, the setup step offers **Connect** so you can try again after the workspace is approved.

### Docs — inspect the original update after first-team access expires

The first-team setup reference shows how to read the prepared update with the installed CLI and match it to the original request. It also identifies the repository and local-project template choices.

### Fixed — Keep the simulated Mac cleanup test deterministic

The fixture advances its clock from the first simulated Darwin refusal so runner delays cannot exhaust the test's confirmation window. The real child-process timeout and reaping tests still use wall time.

### Fixed — returning to a saved computer opens the workspace (#3197)

- Returning to a saved computer through the browser opens with connection controls and reveals the workspace after its team is confirmed. First-team setup stays in the separate setup path.

### Fixed — Preserve uncertain first-team goal delivery

If the first goal has an uncertain outcome and its receipt later disappears,
checking setup preserves that outcome and avoids a second send.

### Fixed — Report first-team setup and update refusals accurately

When the first fleet preparation saves its update request before failing, the
error identifies that request and reports whether the declaration was retained.
The browser update commands explain when the account’s PATH selects a different Claudlobby installation.
