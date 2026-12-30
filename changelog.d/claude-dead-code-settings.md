### Removed — two settings nothing set (#2962)

`VAULT_SYNC_TIMEOUT_S` (read by `vault-sync.sh`, default 300 seconds) and `UTILIZATION_STALL_SECS` (read by `claudlobby/utilization.py`, default 7200 seconds) are no longer read. Nothing in the repository set either, and the defaults are now fixed values, so behavior is unchanged unless one of them was exported into the script's environment; such a value is now ignored.
