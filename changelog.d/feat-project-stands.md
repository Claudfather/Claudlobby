### Added — `project show` says how a project stands

`claudlobby project show KEY` said what a project is. Below that it now says how it stands: what waits for a person, each open goal with its next step, who has each open task and since when, and the last three tasks that ended, with the address of a pull request. It shows at most 5 goals and 10 open tasks, and a last line counts the rest and names the command that shows it. When the record can't be read, one line says why, and what the project is still shows. With `--json` this is the new field `work`; the others stay.

`claudlobby --json workstream show ID` gives each open task `since`: when its holder got it or, when nobody has it, when it was given back or admitted.

The fleet-ops guide names this, and `workstream open --plan`.
