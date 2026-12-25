### Fixed — `deploy-status` takes the Neon organization id from the environment (#2514)

The Neon call passes `--org-id` from `NEON_ORG_ID` instead of a placeholder, and
leaves the option out when that is unset. It prints the tool's own table: the
Python part that could not read the tool's answer is gone. The integration guides
name the variable, and the Neon guide says that `neon orgs list` shows the id.
