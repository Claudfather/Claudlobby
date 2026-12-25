### Fixed — `deploy-status` takes the Neon organization id from the environment (#2514)

The Neon call passes `--org-id` from `NEON_ORG_ID` instead of a placeholder, and
leaves the option out when that is unset. The integration guides name the variable.
