### Added — Linux workspace read entry preflight

`host owner workspace-status --entry-preflight --json` checks the original Linux SYSTEM Tailscale daemon, the configured owner listener and its private route on port 443, absence of a node listener on 8443, and effective HTTPS and Funnel permission for 8443. The command reports eligibility or a refusal code without staging a receipt, changing Serve, or returning host identity or route details. Eligibility reflects the configuration observed during the check.
