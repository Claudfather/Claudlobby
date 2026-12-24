### Changed — a new person's first team works on a new git project

A team started from the website's computer run (`start_team`) is now a `project-team` team over a new git repository on the computer, not a `local-project` team over an empty `~/claudfather-projects/first-team` folder.

- Core picks the project's name when it plans: the first free of `first-project`, `first-project-2` and so on (a name is free when `<name>.git` does not exist or is exactly a fresh starter project). There is no name field: the start intent stays `{}` or `{goal}`. The plan creates the repository at the start (`ensure_local_project`), declares it in the team's `defaults.projects`, and the card shows it as the string `~/claudfather-projects/<name>.git`. The plan carries the name and the start checks it again; a name taken since, or a name that is not the plan's, refuses `preview_lapsed`.
- New refusal `project_unavailable`: git or the folder failed while making the repository. Nothing was started, and pressing Start team again tries again. The view says so (`plane/ui/team-start.js`). Git commands in the plan and the start now stop after 20 seconds, so a hung git cannot hold the update lock.
- The computer run's folders card lists `~/claudfather-projects` and no longer makes `first-team`. Today's nine-card typed guide keeps its `local-project` team and folder through `guide_team_source()`, and its team file is byte for byte as before.
- The card's lines rest on the `project-team` template: "Each bot works in its own copy of the project.", "Shares unfinished work with the reviewer.", "Saves each change separately." and the ask-first line "adding work to your project". The template's mission now says the last two. Today's guide keeps "merging into the main branch".
- A project kept on this computer with no GitHub repository is no longer a "repos is empty" error in a derived registry (`validator.py`).
- `tests/fixtures/team-start-keys.json` holds the start intent shapes, the card keys, the project string pattern and the refusal codes, for the website to copy byte for byte.

Running teams are untouched.
