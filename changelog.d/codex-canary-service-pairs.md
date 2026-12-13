### Changed — Pair permission checks by service in the fleet canary

The manager and worker now attempt each restricted call immediately after a successful call on the same service. The observer distinguishes skipped, overlapping and unconfirmed attempts from a native discovery miss. Every unresolved restriction still blocks promotion.
