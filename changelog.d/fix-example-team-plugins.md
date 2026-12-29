### Fixed — the `revenue-web-app` example team no longer needs the default plugins

The template left the default plugins (clauDNA and superpowers) on with `startup_policy: verify-existing`, so a team made from it was refused where the selected Claude profile lacked one. It now sets `plugins.include_defaults: false`, as the other example teams do, and its README says how to add them. A team already set up keeps its own `fleet.yaml`.
