### Fixed — the credentials check names `config apply` after an edit of `fleet.yaml`

`claudlobby host credentials check` said to apply an edit of `fleet.yaml` through `host update`. The line now names `claudlobby config apply`, and says that a bot or a team added or removed by hand is not applied that way.
