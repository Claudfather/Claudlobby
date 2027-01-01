### Fixed — the `revenue-web-app` example team no longer needs the default plugins

The template left the default plugins (clauDNA and superpowers) on with `startup_policy: verify-existing`, so where the selected Claude profile lacked one, each bot of a team made from it was refused at start. It now sets `plugins.include_defaults: false`, as the other example teams do, and its README says how to add them. A team already set up keeps its own `fleet.yaml`.
