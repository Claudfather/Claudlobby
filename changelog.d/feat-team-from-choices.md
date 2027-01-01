### Added — a team file from what a person chose (`claudlobby/team_from_choices.py`)

`make` turns the choices a person made (the bots, who leads, names, voices, models, a mission) into the team file and into the facts for the card they say yes to. It builds each bot from its own place: a bot of a ready-made team, or one of twelve single bots. Every team goes the same way, and a ready-made team that nobody changed comes out as it is shipped. It reads only the installed package and writes nothing.

New job files make that possible: customer care, writer, planner, chief of staff on a team, and a job in the person's own words. `solo-team` and `solo-project` hold the rules for a bot that works alone. The store team's rules for answering customers are a job file of their own now, so they stay with that bot when another one leads.

### Changed — a team may work without a bot that checks

The choices no longer refuse a team without a checker (`no_reviewer`). Such a team's lead asks the person for each merge with a reason that starts "Nobody on the team checked this:", and shows a text for people outside with the same words. The person's yes to that exact commit stays necessary. A checker that is stopped, busy or said no still counts as one.

### Fixed — a shown name or a bot's mission may start with `/` or `~`

`validate` read such a text as a path and refused the team. Both are a person's words now, and never checked as a path.

### Added — A first team a person put together

- A computer's first team can be one a person put together: their own names, mission, bots and project. The computer checks the choices, shows the finished team on one card, and starts exactly that. Its lead greets the person by the names they chose. No page of the website asks for it yet. A start that was cut off can be started again in the same way, under the same name.
