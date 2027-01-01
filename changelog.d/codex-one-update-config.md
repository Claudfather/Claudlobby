### Added — review and apply settings without changing software (#3447)

Run `claudlobby config apply` to see pending changes and which services would restart. Approve or decline that exact proposal. Scripts can use `--json` to request review without approving anything. Unchanged settings leave running sessions alone.
