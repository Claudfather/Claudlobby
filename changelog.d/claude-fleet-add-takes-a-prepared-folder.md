### Changed — a team that already has its own library or keys in its folder can be added to a running computer

`claudlobby fleet add` refused as soon as the new team's folder, `local/TEAM`, existed. It now takes a folder that holds the team's own `library`, `.env` and `projects.yaml`. The plan names what it found there and will use, on screen and as `uses` with `--json`, and checks the team with it: a team with an expertise of its own passes, and one that names an expertise nobody has is refused for that. The team uses all of it from its first start.

When something in the folder changes between the plan and the start, nothing starts and the command asks for a new plan. A start that fails leaves the team's own files as they were. A `fleet.yaml` in the folder, a link or anything else still refuses, and the refusal names it. A `fleet.yaml.bak`, a `.env.lock` and the Finder's `.DS_Store` may stay.
