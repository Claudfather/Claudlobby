### Docs — owner access, computer runs and composed permissions described as they ship

Corrects statements in the observable-plane, website-boundary, owner-connected-read and task-permissions documents and in the permissions decision record about what the owner server, the connected and SSH transports, the computer run and the composed settings do today, including how to stop the `plane-owner` job.

### Fixed — a database refusal no longer names a command that does not exist

When the Plane database is older than the code, or missing, the refusal told the operator to run `migration apply`, which is not a command. It now says that no command migrates an existing database, and that only the first managed set-up or a backup restore creates one. Three stale code comments are corrected too.
