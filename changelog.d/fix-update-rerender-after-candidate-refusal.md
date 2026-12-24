### Fixed — an update refused before consent can be continued once its cause is fixed

When the candidate's `render` or `prepare` stage refused before the operation was
finalized, every later `host update continue` (and `apply` of the same target)
replayed the same stale render and refused again, so the computer could not update
until someone edited the record by hand. Continuing such an operation now retires
its unconsented candidate render, with the same recorded cleanup intent a completed
render's retirement uses, and renders again from current inputs for the same request
and target. Once finalized, bound to its job or dispatched, the render is the
operation's consent and is never replaced.

### Fixed — a browser-set-up computer's CLI selects its own host policy

An operator shell carries no `CLAUDLOBBY_HOST_SYSTEM_YAML`, so an update run from it
rendered with the shared default and dropped every job only the family's host policy
arms (the lasting owner service), and the updater refused the removal. The stable
launcher of a browser-set-up installation (this account's
`~/.local/share/claudlobby-browser`, holding exactly that `install` and `data`) now
names the family's `host-policy/system.yaml` when the variable is unset, as its own
units do; an explicit variable still wins. This changes every command run through that
launcher: composition writes the family path into units, host backup captures the
family policy, and the owner-service setup checks accept it. The removal refusal now
names the units it would remove and, for a host job, the variable.
