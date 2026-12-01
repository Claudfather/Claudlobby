### Added — Temporary read-only workspace browser trial

Integrate the approved workspace read trial with the Linux owner relay. The trial preserves the selected account's private owner route, including existing direct socket installations, and can be withdrawn through its original receipt.

### Added — derive the saved workspace read listener during owner setup

The owner guide can derive the existing listener configuration from the selected saved reference, the installed private listener, and the current owner binding and connector grant. The public entry verifies the signed enrollment ticket when it receives a request.

### Added — Linux workspace read entry preflight

`host owner workspace-status --entry-preflight --json` checks the original Linux SYSTEM Tailscale daemon, the configured owner listener and its private route on port 443, absence of a node listener on 8443, and effective HTTPS and Funnel permission for 8443. The command reports eligibility or a refusal code without staging a receipt, changing Serve, or returning host identity or route details. Eligibility reflects the configuration observed during the check.

### Added — open a signed-in read-only workspace in Plane

The workspace opens its selected computer through the approved connector and shows Rooms and Tasks. The browser keeps connector tickets briefly in memory and checks local host access through the existing connected-session lifecycle.

An expiring entry ticket resumes live updates from the last delivered cursor. The status drawer shows connection expiry and recovery, and read-only Rooms and Tasks omit write controls.

### Added — Verify a computer’s approved workspace connection

A workspace can verify a host-approved setup receipt through its dedicated read entry. Verification uses a short-lived website ticket scoped to the selected computer and workspace.

### Added — Enable and enroll the first workspace reader

The Linux owner guide can enable the first workspace reader and stage its enrollment with one approval after both local Tailscale daemons confirm the reader’s tagged identity.

### Added — Sign in the dedicated connector from the owner guide

Let the installed owner guide request the first login for the dedicated workspace connector and return its approval link only to the current setup session.

### Added — Remove workspace read access from the owner setup guide

The owner guide can show the current approved connector and ask for explicit confirmation before removing its access. Removing the connector preserves the workspace, computer pairing, and teams.

### Added — grant a workspace connection read access on a paired host (#3215)

The host owner can approve a tagged Tailscale node for one bound workspace or revoke its access. Reads require fresh proof of the signed-in website account. Replacing a session retires its previous credential while other tabs retain theirs.

### Added — Approve workspace connector activation in the owner guide

An operator can approve a short-lived website activation receipt for the current paired workspace and its approved connector. The guide keeps the receipt private and discards it when the underlying authority is removed or replaced.

### Added — Connect through the dedicated tagged Tailscale daemon

A workspace read entry can use a dedicated tagged Tailscale daemon on the same Linux computer to reach the private host.

### Added — Prepare the private entry configuration with owner approval

Enabling a workspace reader now prepares the saved computer’s private entry configuration under the same owner approval.

### Added — Start and verify the installed workspace reader

Start the workspace reader through its installed launcher and confirm the service answers on its private socket before reporting a successful start. Show pending connector approval without starting another sign-in.

### Added — Publish the approved Linux workspace read socket temporarily

The Linux workspace trial can hold a temporary foreground publication on its approved read socket and close it when the listener changes.

### Added — Prepare the isolated Linux workspace trial services

Prepare a fixed pair of unprivileged Linux workspace trial services with isolated state and sockets, and a lifecycle that leaves the existing team and native owner service running.

### Added — Website-authenticated workspace read entry

A separately configured foreground service can relay the canonical read routes for one approved workspace to its private host, using short-lived website proof and current local host authorization.

### Changed — keep Rooms and Tasks open during workspace read access checks (#3216)

A read-only view can refresh its website proof and resume from the recorded stream position. The room stays open and keeps its task history when the stream can resume. Read-only sessions show the actions available to them.
